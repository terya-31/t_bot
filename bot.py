# ============================================================
# БЛОК 1: ИМПОРТ НЕОБХОДИМЫХ БИБЛИОТЕК
# ============================================================

import os
import time
import datetime as dt
from dotenv import load_dotenv

import aiohttp
from aiohttp_socks import ProxyConnector
import asyncio
import uuid

from t_tech.invest import Client, CandleInterval, OrderDirection, OrderType

#from t_tech.invest.constants import INVEST_GRPC_API_SANDBOX  # песочница    from t_tech.invest.constants import INVEST_GRPC_API  # боевой
from t_tech.invest.constants import INVEST_GRPC_API



# ============================================================
# БЛОК 2: ЗАГРУЗКА ПЕРЕМЕННЫХ ОКРУЖЕНИЯ ИЗ ФАЙЛА .env
# ============================================================

# Загружаем переменные окружения (только для локальной разработки)
if os.path.exists('.env'):
    load_dotenv()
else:
    print("ℹ️ Файл .env не найден, используются системные переменные окружения")
TOKEN = os.getenv('INVEST_TOKEN')

# ========== TELEGRAM УВЕДОМЛЕНИЯ ==========
TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN')
TELEGRAM_CHAT_ID = os.getenv('TELEGRAM_CHAT_ID')
PROXY_URL = os.getenv('PROXY_URL')  # Например: socks5://user:pass@ip:port

# ============================================================
# БЛОК 3: НАСТРОЙКИ ТОРГОВОЙ СТРАТЕГИИ
# ============================================================
def find_figi_by_ticker(ticker):
    """
    Находит FIGI инструмента по его тикеру.
    Создаёт временное подключение к API для поиска.
    """
    if not TOKEN:
        print("❌ Токен не найден")
        return None
    
    try:
        # Создаём подключение к API прямо внутри функции
        with Client(TOKEN, target=INVEST_GRPC_API) as client:
            # Ищем среди ETF (для TGLD)
            etfs = client.instruments.etfs()
            for etf in etfs.instruments:
                if etf.ticker == ticker.upper():
                    print(f"✅ Найден FIGI для {ticker}: {etf.figi}")
                    return etf.figi
            
            # Если не нашли среди ETF, ищем среди акций
            shares = client.instruments.shares()
            for share in shares.instruments:
                if share.ticker == ticker.upper():
                    print(f"✅ Найден FIGI для {ticker}: {share.figi}")
                    return share.figi
            
            print(f"❌ Инструмент {ticker} не найден")
            return None
            
    except Exception as e:
        print(f"⚠️ Ошибка поиска FIGI: {e}")
        return None

FIGI = find_figi_by_ticker("SGZH")      # Акции Сбера = BBG004730N88 Акции ГазПрома = BBG004730RP0
LOT = 1
RSI_PERIOD = 30
RSI_OVERBOUGHT = 70
RSI_OVERSOLD = 18
STOP_LOSS_PCT = 0.02       # 2% стоп-лосс
TAKE_PROFIT_PCT = 0.03     # 3% тейк-профит


# ============================================================
# БЛОК 4: ФУНКЦИИ ДЛЯ ТЕХНИЧЕСКОГО АНАЛИЗА
# ============================================================

def get_historical_candles(client, figi, days=5):
    """
    Получает исторические свечи.
    Для 5-минутных свечей безопасный максимум — 5-7 дней.
    """
    
    # Пробуем получить 5-минутные свечи (только за 5 дней)
    try:
        response = client.market_data.get_candles(
            figi=figi,
            from_=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days),
            to=dt.datetime.now(dt.timezone.utc),
            interval=CandleInterval.CANDLE_INTERVAL_5_MIN
        )
        
        if len(response.candles) > 0:
            closes = [float(candle.close.units) + float(candle.close.nano) / 1e9 
                      for candle in response.candles]
            print(f"📊 Получено {len(closes)} свечей (5 мин, {days} дней)")
            return closes
        else:
            print(f"⚠️ Нет данных за {days} дней")
            
    except Exception as e:
        print(f"⚠️ 5-минутные свечи не получены: {e}")
    
    # Если не получилось — пробуем дневные свечи
    try:
        response = client.market_data.get_candles(
            figi=figi,
            from_=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30),
            to=dt.datetime.now(dt.timezone.utc),
            interval=CandleInterval.CANDLE_INTERVAL_DAY
        )
        
        if len(response.candles) > 0:
            closes = [float(candle.close.units) + float(candle.close.nano) / 1e9 
                      for candle in response.candles]
            print(f"📊 Получено {len(closes)} дневных свечей")
            return closes
        else:
            print("❌ Нет дневных данных")
            return []
            
    except Exception as e:
        print(f"❌ Ошибка получения дневных свечей: {e}")
        return []

def calculate_smma(values, period):
    """Рассчитывает SMMA (сглаженное скользящее среднее)"""
    if len(values) < period:
        return sum(values) / len(values)
    
    # Первое значение = SMA
    smma = sum(values[:period]) / period
    # Последующие значения по формуле SMMA
    for i in range(period, len(values)):
        smma = (smma * (period - 1) + values[i]) / period
    return smma

def calculate_rsi(prices, period=14):
    """Рассчитывает RSI с использованием SMMA для лучшего соответствия терминалу"""
    if len(prices) < period + 1:
        return 50
    
    gains = []
    losses = []
    
    for i in range(1, len(prices)):
        change = prices[i] - prices[i-1]
        if change > 0:
            gains.append(change)
            losses.append(0)
        else:
            gains.append(0)
            losses.append(abs(change))
    
    # Используем SMMA вместо SMA
    avg_gain = calculate_smma(gains, period)
    avg_loss = calculate_smma(losses, period)
    
    if avg_loss == 0:
        return 100
    
    rs = avg_gain / avg_loss
    rsi = 100 - (100 / (1 + rs))
    return rsi

def calculate_sma(prices, period=200):
    """
    Рассчитывает простую скользящую среднюю (SMA).
    
    Параметры:
        prices — список цен закрытия (должен быть длиннее period)
        period — период расчёта (200 для долгосрочного тренда)
    
    Возвращает:
        значение SMA или None, если данных недостаточно
    """
    if len(prices) < period:
        return None
    
    # Берём последние `period` цен и считаем среднее
    return sum(prices[-period:]) / period


def get_daily_candles(client, figi, days=250):
    """
    Получает дневные свечи для расчёта SMA.
    Нужно ~250 торговых дней для 200-периодной SMA.
    """
    try:
        response = client.market_data.get_candles(
            figi=figi,
            from_=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days),
            to=dt.datetime.now(dt.timezone.utc),
            interval=CandleInterval.CANDLE_INTERVAL_DAY
        )
        
        if len(response.candles) > 0:
            closes = [float(candle.close.units) + float(candle.close.nano) / 1e9 
                      for candle in response.candles]
            print(f"📊 Получено {len(closes)} дневных свечей для SMA")
            return closes
        else:
            print("⚠️ Нет дневных данных")
            return []
            
    except Exception as e:
        print(f"⚠️ Ошибка получения дневных свечей: {e}")
        return []

# ============================================================
# БЛОК 5: ФУНКЦИИ ДЛЯ РАБОТЫ С ПОЗИЦИЯМИ И ЗАЯВКАМИ
# ============================================================


def get_position(client, account_id):
    """
    Проверяет, есть ли у нас открытая позиция по выбранному FIGI.
    
    Параметры:
        client — подключение к T-Invest API
        account_id — идентификатор брокерского счёта
    
    Возвращает:
        словарь с количеством лотов и средней ценой входа
        если позиции нет — {'lots': 0, 'avg_price': 0}
    """
    positions = client.operations.get_portfolio(account_id=account_id)
    
    for position in positions.positions:
        if position.figi == FIGI:
            avg_price = (float(position.average_position_price.units) + 
                         float(position.average_position_price.nano) / 1e9)
            return {
                "lots": position.quantity.units,
                "avg_price": avg_price
            }
    
    return {"lots": 0, "avg_price": 0}

def get_portfolio_info(client, account_id):
    """Получает информацию о портфеле и возвращает форматированную строку"""
    try:
        portfolio = client.operations.get_portfolio(account_id=account_id)
        
        total_amount = 0
        positions_list = []
        
        for position in portfolio.positions:
            if position.figi == FIGI:
                # Наша позиция
                current_price = position.current_price
                if current_price:
                    price = float(current_price.units) + float(current_price.nano) / 1e9
                else:
                    price = 0
                
                quantity = position.quantity.units
                avg_price = float(position.average_position_price.units) + float(position.average_position_price.nano) / 1e9
                current_value = price * quantity
                
                if quantity > 0:
                    profit_pct = ((price - avg_price) / avg_price * 100) if avg_price > 0 else 0
                    positions_list.append(
                        f"📈 {FIGI[:8]}...\n"
                        f"   Количество: {quantity} лот(ов)\n"
                        f"   Средняя цена: {avg_price:.2f} ₽\n"
                        f"   Текущая цена: {price:.2f} ₽\n"
                        f"   Прибыль: {profit_pct:+.2f}%"
                    )
                
                total_amount += current_value
            else:
                # Другие позиции в портфеле
                if position.current_price:
                    price = float(position.current_price.units) + float(position.current_price.nano) / 1e9
                    quantity = position.quantity.units
                    total_amount += price * quantity
        
        # Формируем сообщение
        message = f"<b>💰 СОСТОЯНИЕ ПОРТФЕЛЯ</b>\n"
        message += f"<b>─────────────────</b>\n"
        message += f"📊 Общая стоимость: {total_amount:.2f} ₽\n\n"
        
        if positions_list:
            message += f"<b>📦 Наши позиции ({FIGI}):</b>\n"
            message += "\n".join(positions_list)
        else:
            message += f"📭 Позиций по {FIGI} нет\n"
        
        # Добавляем информацию о боте
        message += f"\n<b>🤖 Параметры бота:</b>\n"
        message += f"• FIGI: {FIGI}\n"
        message += f"• RSI период: {RSI_PERIOD}\n"
        message += f"• Уровни: {RSI_OVERSOLD} / {RSI_OVERBOUGHT}\n"
        message += f"• Стоп-лосс: {STOP_LOSS_PCT*100}%\n"
        message += f"• Тейк-профит: {TAKE_PROFIT_PCT*100}%\n"
        
        return message
        
    except Exception as e:
        return f"❌ Ошибка получения портфеля: {e}"

def place_order(client, account_id, order_type, lots):
    """Выставляет рыночную заявку только если lots > 0"""
    if lots <= 0:
        print(f"⚠️ Попытка {order_type} с lots={lots} — пропускаем")
        return None
    
    direction = OrderDirection.ORDER_DIRECTION_BUY if order_type == "buy" else OrderDirection.ORDER_DIRECTION_SELL
    order_id = str(uuid.uuid4())
    
    try:
        order = client.orders.post_order(
            figi=FIGI,
            quantity=lots,
            price=None,
            direction=direction,
            account_id=account_id,
            order_type=OrderType.ORDER_TYPE_MARKET,
            order_id=order_id
        )
        return order
    except Exception as e:
        print(f"❌ Ошибка заявки {order_type}: {e}")
        return None


# ============================================================
# БЛОК 6: ОСНОВНАЯ ФУНКЦИЯ (ТОРГОВЫЙ БОТ)
# ============================================================

def main():
    print("🚀 Запуск торгового бота")
    print("=" * 50)
    if not TOKEN:
        print("❌ Ошибка: токен не найден.")
        return

    # Подключаемся к API песочницы
    with Client(TOKEN, target=INVEST_GRPC_API) as client:              # with Client(TOKEN, target=INVEST_GRPC_API_SANDBOX) as client:
        # Для реального счёта получаем список брокерских счетов
        accounts = client.users.get_accounts()
        if not accounts.accounts:
            print("❌ Нет доступных счетов")
            return

        account_id = accounts.accounts[0].id
        print(f"✅ Используется реальный счёт: {account_id}")

        # Проверяем баланс портфеля (опционально)
        try:
            portfolio = client.operations.get_portfolio(account_id=account_id)
            total_amount = 0
            for position in portfolio.positions:
                if position.current_price:
                    price = float(position.current_price.units) + float(position.current_price.nano) / 1e9
                    total_amount += price * position.quantity.units
            print(f"💰 Текущий баланс портфеля: {total_amount:.2f} ₽")
        except Exception as e:
            print(f"⚠️ Не удалось получить баланс: {e}")


        print(f"📊 Торгуем: FIGI={FIGI}")
        print("=" * 50)

        last_info_sent = 0

        # Основной торговый цикл
        while True:
            lot = LOT
            try:
                # 1. Получаем историю цен
                candles = get_historical_candles(client, FIGI, days=5)  # используем 25 дней для надёжности
                if len(candles) < RSI_PERIOD + 1:
                    print("⏳ Недостаточно данных для расчёта RSI...")
                    time.sleep(10)
                    continue
                
                # 2. Считаем RSI и текущую цену
                rsi = calculate_rsi(candles, RSI_PERIOD)
                current_price = candles[-1]
                print(f"📈 Текущая цена: {current_price:.2f} | RSI: {rsi:.1f}")
                
                # 3. Получаем текущую позицию
                position = get_position(client, account_id)
                
                # 4. Проверяем стоп-лосс и тейк-профит
                if position["lots"] > 0:
                    entry_price = position["avg_price"]
                    print("Текущая цена:", entry_price)
                    

                    

                    # Стоп-лосс
                    if current_price <= entry_price * (1 - STOP_LOSS_PCT):
                        print(f"🛑 Стоп-лосс! Цена {current_price:.2f} ≤ {entry_price * (1 - STOP_LOSS_PCT):.2f}")
                        place_order(client, account_id, "sell", lot)
                        print("✅ Позиция закрыта по стоп-лоссу")
                        info_message = f"✅ Позиция закрыта по стоп-лоссу\n"
                        info_message += f"<b>─────────────────</b>\n"
                        send_sync_message(info_message)
                        time.sleep(5)
                        continue
                    
                    # Тейк-профит
                    #if current_price >= entry_price * (1 + TAKE_PROFIT_PCT):
                        #pass
                        #print(f"💰 Тейк-профит! Цена {current_price:.2f} ≥ {entry_price * (1 + TAKE_PROFIT_PCT):.2f}")
                        #place_order(client, account_id, "sell", lot)
                        #print("✅ Позиция закрыта по тейк-профиту")
                        #info_message = f"✅ Позиция закрыта по тейк-профиту\n"
                        #info_message += f"<b>─────────────────</b>\n"
                        #send_sync_message(info_message)
                        #time.sleep(5)
                        #continue
                
                # 5. Сигналы на вход по RSI + фильтр тренда (SMA 200)
                if rsi < RSI_OVERSOLD:
                    if position["lots"] == 0:
                        # Получаем дневные свечи для SMA
                        daily_candles = get_daily_candles(client, FIGI, days=250)
                        sma_200 = calculate_sma(daily_candles, 200)
                        
                        if sma_200 is None:
                            print("⏳ Недостаточно данных для SMA 200, пропускаем сигнал")
                        elif current_price > sma_200:
                            print(f"🔵 Сигнал ПОКУПКИ (RSI={rsi:.1f} < {RSI_OVERSOLD}, цена {current_price:.2f} > SMA200 {sma_200:.2f})")
                            place_order(client, account_id, "buy", 1)
                            print("✅ Заявка на покупку исполнена")
                        else:
                            print(f"⚠️ Сигнал покупки проигнорирован: цена {current_price:.2f} ниже SMA200 {sma_200:.2f} (падающий тренд)")
                    else:
                        print(f"ℹ️ Сигнал покупки, но позиция уже есть")

                elif rsi > RSI_OVERBOUGHT:
                    if position["lots"] > 0:
                        print(f"🔴 Сигнал ПРОДАЖИ (RSI={rsi:.1f} > {RSI_OVERBOUGHT})")
                        print(f"📦 Продаём {str(lot)} лотов")
                        place_order(client, account_id, "sell", lot) # количество лотов на продажу менять здесь
                        print("✅ Заявка на продажу исполнена")
                        info_message = f"✅ Заявка на продажу исполнена по RSI\n"
                        info_message += f"<b>─────────────────</b>\n"
                        send_sync_message(info_message)
                    else:
                        print(f"ℹ️ Сигнал продажи, но позиции нет (RSI={rsi:.1f})")

                
                # В основном цикле после получения позиции
                # Добавьте отправку информации каждые N минут (например, 60)
                
                current_time = time.time()

                if current_time - last_info_sent > 3600:  # раз в час
                    info_message = get_portfolio_info(client, account_id)
                    send_sync_message(info_message)
                    last_info_sent = current_time

                # Ждём 30 секунд
                time.sleep(30)

            except KeyboardInterrupt:
                print("\n👋 Бот остановлен пользователем")
                break
            except Exception as e:
                print(f"⚠️ Ошибка: {e}")
                time.sleep(30)


# ============================================================
# БЛОК 7: ТЕЛЕГРАММ БОТ
# ============================================================

import aiohttp
import asyncio
import os
from aiohttp_socks import ProxyConnector

# ========== TELEGRAM УВЕДОМЛЕНИЯ ==========
TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN')
TELEGRAM_CHAT_ID = os.getenv('TELEGRAM_CHAT_ID')
PROXY_URL = os.getenv('PROXY_URL')

async def send_telegram_message(message):
    """Отправляет сообщение в Telegram через прокси"""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("⚠️ Telegram не настроен: нет токена или chat_id")
        return False
    
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML"
    }
    
    print(f"📤 Отправка в Telegram: {message[:50]}...")
    
    try:
        if PROXY_URL:
            print(f"🔄 Используется прокси: {PROXY_URL.split('@')[-1] if '@' in PROXY_URL else PROXY_URL}")
            connector = ProxyConnector.from_url(PROXY_URL)
        else:
            print("🔄 Прокси не используется")
            connector = None
        
        async with aiohttp.ClientSession(connector=connector) as session:
            async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                if resp.status == 200:
                    print("✅ Сообщение отправлено в Telegram")
                    return True
                else:
                    error_text = await resp.text()
                    print(f"❌ Ошибка Telegram API: {resp.status} - {error_text}")
                    return False
                    
    except asyncio.TimeoutError:
        print("❌ Таймаут подключения к Telegram")
        return False
    except Exception as e:
        print(f"❌ Ошибка отправки в Telegram: {e}")
        return False

def send_sync_message(message):
    """Синхронная обёртка для отправки сообщений"""
    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        result = loop.run_until_complete(send_telegram_message(message))
        loop.close()
        return result
    except Exception as e:
        print(f"❌ Ошибка при отправке сообщения: {e}")
        return False


# ============================================================
# БЛОК 8: ЗАПУСК БОТА
# ============================================================

if __name__ == "__main__":
    main()