import os
import time
import datetime as dt
import logging
from logging.handlers import RotatingFileHandler
from dotenv import load_dotenv

import aiohttp
import asyncio
import uuid

from t_tech.invest import Client, CandleInterval, OrderDirection, OrderType, InstrumentIdType
from t_tech.invest.constants import INVEST_GRPC_API, INVEST_GRPC_API_SANDBOX
from t_tech.invest.exceptions import UnauthenticatedError, RequestError

# ---------- Логирование ----------
logger = logging.getLogger("bot")
logger.setLevel(logging.INFO)
fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
sh = logging.StreamHandler()
sh.setFormatter(fmt)
logger.addHandler(sh)
try:
    fh = RotatingFileHandler("/app/bot.log", maxBytes=5_000_000, backupCount=3)
    fh.setFormatter(fmt)
    logger.addHandler(fh)
except Exception:
    pass

# ---------- .env ----------
if os.path.exists(".env"):
    load_dotenv()
else:
    logger.info("Файл .env не найден, используются системные переменные окружения")

TOKEN = os.getenv("INVEST_TOKEN")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
PROXY_URL = os.getenv("PROXY_URL")
USE_SANDBOX = os.getenv("USE_SANDBOX", "false").lower() == "true"
ACCOUNT_ID = os.getenv("ACCOUNT_ID")  # если задан — используем его, иначе первый

TARGET = INVEST_GRPC_API_SANDBOX if USE_SANDBOX else INVEST_GRPC_API

# ---------- Инструменты ----------
# Тикер -> параметры. FIGI резолвится при старте.
INSTRUMENTS = {
    "FEES": {
        "lot": 1,                 # минимальный шаг докупки (лотов)
        "entry_rub": 5000,        # целевая сумма входа, ₽ (если задано — lot игнорируется)
        "max_lots": 5,            # максимум лотов в позиции
        "rsi_period": 30,
        "rsi_oversold": 18,
        "rsi_overbought": 70,
        "stop_loss_pct": 0.02,
        "take_profit_pct": 0.03,
        "buy_on_dip": True,       # докупать ли при повторном сигнале
    },
    "HYDR": {
        "lot": 1,
        "entry_rub": 5000,
        "max_lots": 5,
        "rsi_period": 30,
        "rsi_oversold": 18,
        "rsi_overbought": 70,
        "stop_loss_pct": 0.02,
        "take_profit_pct": 0.03,
        "buy_on_dip": True,
    },
    "FIXR": {
        "lot": 1,
        "entry_rub": 5000,
        "max_lots": 5,
        "rsi_period": 30,
        "rsi_oversold": 18,
        "rsi_overbought": 70,
        "stop_loss_pct": 0.02,
        "take_profit_pct": 0.03,
        "buy_on_dip": True,
    },
}

# ---------- Глобальные лимиты ----------
MAX_DAILY_LOSS_PCT = 0.05        # 5% от стоимости портфеля — стоп торговли на день
MAX_TRADES_PER_DAY = 20
INFO_INTERVAL_SEC = 3600         # уведомление о портфеле раз в час
LOOP_SLEEP_SEC = 30
TRADING_TZ = dt.timezone(dt.timedelta(hours=3))  # MSK
TRADING_START = dt.time(10, 0)
TRADING_END = dt.time(18, 50)

# ---------- Состояние ----------
STATE = {
    "last_info_sent": 0,
    "trades_today": 0,
    "daily_pnl": 0.0,
    "day": dt.datetime.now(TRADING_TZ).date(),
    "last_known_price": {},   # figi -> float
    "figi_map": {},           # ticker -> figi
}

def quotation_to_float(q):
    return float(q.units) + float(q.nano) / 1e9


def is_trading_time():
    now = dt.datetime.now(TRADING_TZ)
    if now.weekday() >= 5:
        return False
    return TRADING_START <= now.time() <= TRADING_END


def reset_daily_if_needed():
    today = dt.datetime.now(TRADING_TZ).date()
    if STATE["day"] != today:
        STATE["day"] = today
        STATE["trades_today"] = 0
        STATE["daily_pnl"] = 0.0
        logger.info("Сброшены дневные счётчики")


def resolve_figis(client):
    """Резолвит FIGI для всех тикеров из INSTRUMENTS. Возвращает dict ticker->figi."""
    result = {}
    try:
        shares = client.instruments.shares()
        etfs = client.instruments.etfs()
        all_inst = list(shares.instruments) + list(etfs.instruments)
        by_ticker = {i.ticker.upper(): i.figi for i in all_inst}
        for ticker in INSTRUMENTS:
            figi = by_ticker.get(ticker.upper())
            if figi:
                result[ticker] = figi
                logger.info(f"✅ {ticker} -> {figi}")
            else:
                logger.warning(f"❌ Тикер {ticker} не найден")
    except UnauthenticatedError:
        raise
    except Exception as e:
        logger.error(f"Ошибка резолва FIGI: {e}")
    return result

def get_candles(client, figi, interval, days):
    try:
        response = client.market_data.get_candles(
            figi=figi,
            from_=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days),
            to=dt.datetime.now(dt.timezone.utc),
            interval=interval,
        )
        closes = [quotation_to_float(c.close) for c in response.candles]
        return closes
    except UnauthenticatedError:
        raise
    except Exception as e:
        logger.warning(f"Ошибка свечей {figi}: {e}")
        return []


def get_last_price(client, figi):
    try:
        resp = client.market_data.get_last_prices(figi=[figi])
        if resp.last_prices:
            return quotation_to_float(resp.last_prices[0].price)
    except UnauthenticatedError:
        raise
    except Exception as e:
        logger.warning(f"Ошибка last_price {figi}: {e}")
    return None


def calculate_smma(values, period):
    if len(values) < period:
        return sum(values) / len(values)
    smma = sum(values[:period]) / period
    for i in range(period, len(values)):
        smma = (smma * (period - 1) + values[i]) / period
    return smma


def calculate_rsi(prices, period=14):
    if len(prices) < period + 1:
        return 50
    gains, losses = [], []
    for i in range(1, len(prices)):
        change = prices[i] - prices[i - 1]
        gains.append(max(change, 0))
        losses.append(max(-change, 0))
    avg_gain = calculate_smma(gains, period)
    avg_loss = calculate_smma(losses, period)
    if avg_loss == 0:
        return 100
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def calculate_sma(prices, period=200):
    if len(prices) < period:
        return None
    return sum(prices[-period:]) / period

def get_positions_map(client, account_id):
    """Возвращает {figi: {'lots': int, 'avg_price': float}}."""
    result = {}
    try:
        portfolio = client.operations.get_portfolio(account_id=account_id)
        for p in portfolio.positions:
            if p.quantity.units > 0:
                result[p.figi] = {
                    "lots": p.quantity.units,
                    "avg_price": quotation_to_float(p.average_position_price),
                }
    except UnauthenticatedError:
        raise
    except Exception as e:
        logger.error(f"Ошибка портфеля: {e}")
    return result


def get_portfolio_value(client, account_id):
    try:
        portfolio = client.operations.get_portfolio(account_id=account_id)
        total = 0.0
        for p in portfolio.positions:
            if p.current_price and p.quantity.units:
                total += quotation_to_float(p.current_price) * p.quantity.units
        return total
    except Exception:
        return 0.0


def place_order(client, account_id, figi, direction, lots):
    if lots <= 0:
        return None
    d = OrderDirection.ORDER_DIRECTION_BUY if direction == "buy" else OrderDirection.ORDER_DIRECTION_SELL
    order_id = str(uuid.uuid4())
    try:
        order = client.orders.post_order(
            figi=figi,
            quantity=lots,
            price=None,
            direction=d,
            account_id=account_id,
            order_type=OrderType.ORDER_TYPE_MARKET,
            order_id=order_id,
        )
        STATE["trades_today"] += 1
        logger.info(f"✅ Заявка {direction} {figi} x{lots} исполнена (id={order_id})")
        return order
    except UnauthenticatedError:
        raise
    except Exception as e:
        logger.error(f"❌ Ошибка заявки {direction} {figi}: {e}")
        return None

def check_exits(client, account_id, positions):
    """
    Проверяет стоп-лосс и тейк-профит по всем инструментам.
    Использует get_last_prices, поэтому не зависит от свечей.
    Возвращает список сообщений для Telegram.
    """
    messages = []
    for ticker, figi in STATE["figi_map"].items():
        pos = positions.get(figi)
        if not pos or pos["lots"] <= 0:
            continue
        cfg = INSTRUMENTS[ticker]
        price = get_last_price(client, figi)
        if price is None:
            continue
        STATE["last_known_price"][figi] = price
        entry = pos["avg_price"]
        if entry <= 0:
            continue

        if price <= entry * (1 - cfg["stop_loss_pct"]):
            logger.info(f"🛑 Стоп-лосс {ticker}: {price:.2f} <= {entry*(1-cfg['stop_loss_pct']):.2f}")
            place_order(client, account_id, figi, "sell", pos["lots"])
            messages.append(
                f"🛑 <b>Стоп-лосс {ticker}</b>\n"
                f"Цена: {price:.2f} ₽ (вход {entry:.2f} ₽)\n"
                f"Продано лотов: {pos['lots']}"
            )
            continue

        if price >= entry * (1 + cfg["take_profit_pct"]):
            logger.info(f"💰 Тейк-профит {ticker}: {price:.2f} >= {entry*(1+cfg['take_profit_pct']):.2f}")
            place_order(client, account_id, figi, "sell", pos["lots"])
            messages.append(
                f"💰 <b>Тейк-профит {ticker}</b>\n"
                f"Цена: {price:.2f} ₽ (вход {entry:.2f} ₽)\n"
                f"Продано лотов: {pos['lots']}"
            )
    return messages


def build_portfolio_message(client, account_id, positions):
    lines = ["<b>💰 СОСТОЯНИЕ ПОРТФЕЛЯ</b>", "─────────────────"]
    total = get_portfolio_value(client, account_id)
    lines.append(f"📊 Общая стоимость: {total:.2f} ₽")
    lines.append("")

    for ticker, figi in STATE["figi_map"].items():
        pos = positions.get(figi)
        if pos and pos["lots"] > 0:
            price = STATE["last_known_price"].get(figi, 0)
            entry = pos["avg_price"]
            pnl = ((price - entry) / entry * 100) if entry > 0 else 0
            lines.append(
                f"📈 <b>{ticker}</b>: {pos['lots']} лот(ов)\n"
                f"   вход {entry:.2f} ₽ | тек. {price:.2f} ₽ | {pnl:+.2f}%"
            )
        else:
            lines.append(f"📭 <b>{ticker}</b>: позиции нет")
    return "\n".join(lines)


_telegram_loop = None

def _get_loop():
    global _telegram_loop
    if _telegram_loop is None or _telegram_loop.is_closed():
        _telegram_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_telegram_loop)
    return _telegram_loop


async def send_telegram_message(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "HTML"}
    try:
        connector = ProxyConnector.from_url(PROXY_URL) if PROXY_URL else None
        async with aiohttp.ClientSession(connector=connector) as session:
            async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                if resp.status == 200:
                    return True
                logger.error(f"Telegram API {resp.status}: {await resp.text()}")
                return False
    except Exception as e:
        logger.error(f"Ошибка Telegram: {e}")
        return False


def send_sync_message(message):
    try:
        return _get_loop().run_until_complete(send_telegram_message(message))
    except Exception as e:
        logger.error(f"Ошибка отправки: {e}")
        return False

def get_lot_size(client, figi):
    """
    Возвращает размер лота (кол-во акций в 1 лоте) для инструмента.
    Кэшируется в STATE, чтобы не дёргать API каждый цикл.
    """
    cache = STATE.setdefault("lot_size_cache", {})
    if figi in cache:
        return cache[figi]
    try:
        inst = client.instruments.get_instrument_by(
            id_type=InstrumentIdType.INSTRUMENT_ID_TYPE_FIGI, id=figi
        )
        lot = inst.instrument.lot
        cache[figi] = lot
        logger.info(f"📦 {figi}: lot_size={lot}")
        return lot
    except UnauthenticatedError:
        raise
    except Exception as e:
        logger.warning(f"Не удалось получить lot_size для {figi}: {e}")
        return 1  # безопасный fallback


def calc_lots_by_rub(client, figi, price, target_rub):
    """
    Сколько лотов купить на target_rub рублей по цене price.
    Возвращает int >= 0.
    """
    if price <= 0 or target_rub <= 0:
        return 0
    lot_size = get_lot_size(client, figi)
    lot_cost = price * lot_size
    if lot_cost <= 0:
        return 0
    return int(target_rub // lot_cost)


def calc_entry_lots(client, figi, price, cfg, current_lots):
    """
    Определяет, сколько лотов докупить с учётом:
      - cfg['max_lots'] — максимальный размер позиции в лотах
      - cfg['entry_rub'] — целевая сумма входа в рублях (опционально)
      - cfg['lot'] — минимальный шаг докупки (по умолчанию 1)
    Возвращает количество лотов к покупке (0 — не покупать).
    """
    max_lots = cfg.get("max_lots", 1)
    if current_lots >= max_lots:
        return 0

    entry_rub = cfg.get("entry_rub")
    if entry_rub:
        want = calc_lots_by_rub(client, figi, price, entry_rub)
    else:
        want = cfg.get("lot", 1)

    # Не превышаем max_lots
    remaining = max_lots - current_lots
    qty = min(want, remaining)
    return max(qty, 0)

def main():
    logger.info("🚀 Запуск торгового бота")

    if not TOKEN:
        logger.error("❌ INVEST_TOKEN не задан")
        return

    # Проверка Telegram
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.warning("⚠️ Telegram не настроен — уведомления не будут отправляться")

    try:
        with Client(TOKEN, target=TARGET) as client:
            # Резолв FIGI
            STATE["figi_map"] = resolve_figis(client)
            if not STATE["figi_map"]:
                logger.error("❌ Ни один инструмент не найден, завершаем")
                return

            # Счёт
            if ACCOUNT_ID:
                account_id = ACCOUNT_ID
            else:
                accounts = client.users.get_accounts()
                if not accounts.accounts:
                    logger.error("❌ Нет доступных счетов")
                    return
                account_id = accounts.accounts[0].id
            logger.info(f"✅ Счёт: {account_id} (sandbox={USE_SANDBOX})")

            portfolio_value = get_portfolio_value(client, account_id)
            logger.info(f"💰 Стоимость портфеля: {portfolio_value:.2f} ₽")

            while True:
                try:
                    reset_daily_if_needed()

                    # 1. Позиции (один запрос на цикл)
                    positions = get_positions_map(client, account_id)

                    # 2. Выходы — всегда, даже вне торговой сессии
                    exit_msgs = check_exits(client, account_id, positions)
                    for m in exit_msgs:
                        send_sync_message(m)

                    # 3. Дневной лимит убытка
                    if portfolio_value > 0 and STATE["daily_pnl"] <= -MAX_DAILY_LOSS_PCT * portfolio_value:
                        logger.warning("⛔ Дневной лимит убытка достигнут — торговля приостановлена")
                        time.sleep(LOOP_SLEEP_SEC)
                        continue

                    # 4. Входы — только в торговую сессию
                    if is_trading_time() and STATE["trades_today"] < MAX_TRADES_PER_DAY:
                        for ticker, figi in STATE["figi_map"].items():
                            cfg = INSTRUMENTS[ticker]
                            closes = get_candles(client, figi, CandleInterval.CANDLE_INTERVAL_5_MIN, days=5)
                            if len(closes) < cfg["rsi_period"] + 1:
                                logger.info(f"⏳ {ticker}: недостаточно данных")
                                continue

                            rsi = calculate_rsi(closes, cfg["rsi_period"])
                            price = closes[-1]
                            STATE["last_known_price"][figi] = price
                            pos = positions.get(figi, {"lots": 0, "avg_price": 0})

                            # --- СИГНАЛ ПОКУПКИ ---
                            if rsi < cfg["rsi_oversold"]:
                                # Фильтр тренда: цена выше SMA200 (дневная)
                                daily = get_candles(client, figi, CandleInterval.CANDLE_INTERVAL_DAY, days=250)
                                sma200 = calculate_sma(daily, 200)
                                if sma200 is None:
                                    logger.info(f"⏳ {ticker}: нет SMA200, пропуск")
                                    continue
                                if price <= sma200:
                                    logger.info(f"⚠️ {ticker}: сигнал отклонён, price {price:.2f} <= SMA200 {sma200:.2f}")
                                    continue

                                # Если позиция уже есть — докупаем только если buy_on_dip
                                if pos["lots"] > 0 and not cfg.get("buy_on_dip", False):
                                    logger.info(f"ℹ️ {ticker}: сигнал покупки, но позиция уже есть и докупка выключена")
                                    continue

                                qty = calc_entry_lots(client, figi, price, cfg, pos["lots"])
                                if qty <= 0:
                                    logger.info(f"ℹ️ {ticker}: лимит max_lots={cfg['max_lots']} достигнут (сейчас {pos['lots']})")
                                    continue

                                logger.info(
                                    f"🔵 {ticker} BUY qty={qty} RSI={rsi:.1f} "
                                    f"price={price:.2f} > SMA200={sma200:.2f} "
                                    f"pos={pos['lots']}->{pos['lots']+qty}"
                                )
                                order = place_order(client, account_id, figi, "buy", qty)
                                if order:
                                    send_sync_message(
                                        f"🔵 <b>Покупка {ticker}</b>\n"
                                        f"Лотов: {qty} (позиция {pos['lots']}→{pos['lots']+qty}/{cfg['max_lots']})\n"
                                        f"Цена: {price:.2f} ₽ | RSI: {rsi:.1f}\n"
                                        f"SMA200: {sma200:.2f} ₽"
                                    )

                            # --- СИГНАЛ ПРОДАЖИ ---
                            elif rsi > cfg["rsi_overbought"] and pos["lots"] > 0:
                                logger.info(f"🔴 {ticker} SELL RSI={rsi:.1f} lots={pos['lots']}")
                                order = place_order(client, account_id, figi, "sell", pos["lots"])
                                if order:
                                    send_sync_message(
                                        f"🔴 <b>Продажа {ticker}</b>\n"
                                        f"Лотов: {pos['lots']} | Цена: {price:.2f} ₽ | RSI: {rsi:.1f}"
                                    )

                            else:
                                logger.info(f"ℹ️ {ticker} RSI={rsi:.1f} price={price:.2f} pos={pos['lots']}")
                    

                    # 5. Информационное сообщение раз в час
                    now = time.time()
                    if now - STATE["last_info_sent"] > INFO_INTERVAL_SEC:
                        send_sync_message(build_portfolio_message(client, account_id, positions))
                        STATE["last_info_sent"] = now

                    time.sleep(LOOP_SLEEP_SEC)

                except KeyboardInterrupt:
                    logger.info("👋 Остановлено пользователем")
                    break
                except UnauthenticatedError as e:
                    logger.error(f"❌ Токен недействителен: {e}. Останавливаем бота.")
                    send_sync_message("❌ Токен недействителен, бот остановлен")
                    break
                except RequestError as e:
                    logger.warning(f"⚠️ Ошибка API: {e}")
                    time.sleep(60)
                except Exception as e:
                    logger.exception(f"⚠️ Непредвиденная ошибка: {e}")
                    time.sleep(30)

    except UnauthenticatedError as e:
        logger.error(f"❌ Токен недействителен при старте: {e}")
        send_sync_message("❌ Токен недействителен, бот не запущен")

if __name__ == "__main__": main()
