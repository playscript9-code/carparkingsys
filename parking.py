import time
import json
import threading
import asyncio
import websockets
import random
from datetime import datetime
from jikko.jikko import *

# [소스 1] 하드웨어 충돌 방지를 위한 LockingProxy
class LockingProxy:
    def __init__(self, obj, lock):
        self._obj, self._lock = obj, lock
    def __getattr__(self, name):
        attr = getattr(self._obj, name)
        if callable(attr):
            def wrapper(*args, **kwargs):
                with self._lock: return attr(*args, **kwargs)
            return wrapper
        return attr

# 초기화 [소스 1]
raw_jk = Pyjikko()
raw_jk.serial_connect('COM4') 
raw_jk.start()
lock = threading.Lock()
jk = LockingProxy(raw_jk, lock)

# 전역 상태 관리
parking_data = {
    "max_cars": 6,
    "spots": [], # {"id": "A1", "occupied": False, "plate": ""} 형식
    "neo_status": "steady_green",
    "parking_status": "PARKING OPEN",
    "total_exited_count": 0,
    "total_revenue": 0
}
connected_clients = set() # [소스 2]
server_loop = None  # 전역 이벤트 루프

def generate_plate():
    """차량 입차 시 사용할 임의 번호판을 생성합니다.
    랜덤 숫자와 한글 조합으로 유사 번호판 문자열을 반환합니다.
    """
    hangeul = ['가', '나', '다', '라', '마', '거', '너', '더', '러', '머', '버', '서', '어', '저']
    return f"{random.randint(10, 99)}{random.choice(hangeul)} {random.randint(1000, 9999)}"


def init_spots(count):
    """주차장 자리를 초기화하고 기본 상태를 설정합니다.
    max_cars 수 만큼의 빈 자리를 parking_data['spots']에 생성합니다.
    """
    parking_data["spots"] = []
    for i in range(count):
        parking_data["spots"].append({
            "id": f"A{i+1}",
            "occupied": False,
            "plate": "",
            "entry_time": "",
            "entry_timestamp": None,
            "duration": "00:00:00",
            "fee": 0
        })

NEO_PIN = 7

init_spots(parking_data["max_cars"])

lcd_initialized = False

neo_initialized = False

def init_lcd():
    """LCD 디스플레이를 초기화합니다.
    처음 한 번만 lcd_set을 호출한 뒤 초기화 플래그를 설정합니다.
    """
    global lcd_initialized
    if lcd_initialized:
        return
    try:
        if hasattr(jk, 'lcd_set'):
            jk.lcd_set(0x27, 16, 2)
            print("[LCD] lcd_set 초기화 완료")
        lcd_initialized = True
    except Exception as e:
        print(f"[LCD Warning] lcd_set 초기화 실패: {e}")
        import traceback
        traceback.print_exc()


def init_neopixel():
    """NeoPixel LED를 초기화합니다.
    하드웨어가 있으면 LED 개수와 밝기를 설정합니다.
    """
    global neo_initialized
    if neo_initialized:
        return
    try:
        if hasattr(jk, 'neopixel_set') and hasattr(jk, 'neopixel_bright'):
            jk.neopixel_set(NEO_PIN, 4)
            jk.neopixel_bright(NEO_PIN, 20)
            print("[Neopixel] 초기화 완료")
        neo_initialized = True
    except Exception as e:
        print(f"[Neopixel Warning] 초기화 실패: {e}")
        import traceback
        traceback.print_exc()


def neo_display_all(r, g, b):
    """네오픽셀 전체를 지정한 색으로 점등합니다."""
    if hasattr(jk, 'neopixel_display_all'):
        jk.neopixel_display_all(NEO_PIN, r, g, b)


def neo_clear():
    """네오픽셀 LED를 모두 끕니다."""
    if hasattr(jk, 'neopixel_clear'):
        jk.neopixel_clear(NEO_PIN)


def set_neo_status(status):
    """NeoPixel 표시 상태를 parking_data에 기록하고 웹 클라이언트에 브로드캐스트합니다."""
    parking_data["neo_status"] = status
    broadcast(json.dumps({"type": "update", "data": parking_data}))


def blink_neopixel_all(r, g, b, duration, interval):
    """NeoPixel 전체를 깜빡이게 합니다.
    지정 시간 동안 켜고 끄는 동작을 반복합니다.
    """
    init_neopixel()
    end_time = time.time() + duration
    while time.time() < end_time:
        neo_display_all(r, g, b)
        time.sleep(interval)
        neo_clear()
        time.sleep(interval)


def neo_monitor_loop():
    """parking_data['neo_status']에 따라 NeoPixel 상태를 지속적으로 갱신하는 백그라운드 루프입니다."""
    init_neopixel()
    while True:
        if parking_data["neo_status"] == "blink_red":
            neo_display_all(255, 0, 0)
            time.sleep(0.5)
            neo_clear()
            time.sleep(0.5)
        elif parking_data["neo_status"] == "blink_green":
            neo_display_all(0, 255, 0)
            time.sleep(0.5)
            neo_clear()
            time.sleep(0.5)
        elif parking_data["neo_status"] == "steady_green":
            neo_display_all(0, 255, 0)
            time.sleep(1)
        elif parking_data["neo_status"] == "steady_red":
            neo_display_all(255, 0, 0)
            time.sleep(1)
        else:
            neo_clear()
            time.sleep(1)


def format_duration(seconds):
    """초 단위 값을 시:분:초 문자열로 변환합니다."""
    minutes, sec = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{sec:02d}"


def calculate_fee(seconds):
    """주차한 시간을 요금으로 계산합니다.
    30초 단위로 1000원을 부과합니다.
    """
    blocks = max(1, int((seconds + 29) // 30))
    return blocks * 1000


def refresh_parking_status():
    """현재 주차 상태를 점검하여 만차 여부를 parking_data에 반영합니다."""
    occupied_count = sum(1 for s in parking_data["spots"] if s["occupied"])
    if occupied_count >= parking_data["max_cars"]:
        parking_data["parking_status"] = "FULL"
    else:
        parking_data["parking_status"] = "PARKING OPEN"


def update_lcd_status(message):
    """LCD에 현재 주차 현황과 상태 메시지를 출력합니다.
    현재 입차 수와 잔여 공간을 계산하여 16x2 LCD에 표시합니다.
    """
    try:
        if not lcd_initialized:
            init_lcd()
        if not hasattr(jk, 'lcd_display'):
            return

        occupied_count = sum(1 for s in parking_data["spots"] if s["occupied"])
        remain_count = parking_data["max_cars"] - occupied_count
        line1 = f"CUR:{occupied_count:>2} REM:{remain_count:>2}".ljust(16)
        status_text = message[:16].ljust(16)

        if hasattr(jk, 'lcd_clear'):
            jk.lcd_clear()
        jk.lcd_display(0, 0, line1)
        jk.lcd_display(0, 1, status_text)
        print(f"[LCD] {line1} | {status_text}")
    except Exception as e:
        print(f"[LCD Warning] lcd_display 실패: {e}")
        import traceback
        traceback.print_exc()


def execute_servo_gate(message_lcd):
    """서보를 열고 닫으며 LED와 LCD 상태를 함께 제어합니다.
    입차 또는 출차 메시지에 따라 NeoPixel 상태를 업데이트하고 상태를 브로드캐스트합니다.
    """
    try:
        print(f"[Servo] 서보 열기 시작: {message_lcd}")
        jk.servo_degree(8, 90)
        print("[Servo] 서보 90도 회전 완료")

        update_lcd_status(message_lcd)

        if message_lcd == "WELCOME!":
            set_neo_status("blink_green")
            blink_neopixel_all(0, 255, 0, 5, 0.5)
        elif message_lcd == "GOOD BYE":
            set_neo_status("blink_red")
            blink_neopixel_all(255, 0, 0, 5, 0.5)

        time.sleep(1)  # 1초간 열림 유지
        
        print("[Servo] 서보 닫기 시작")
        jk.servo_degree(8, 0)
        print("[Servo] 서보 0도 회전 완료")

        refresh_parking_status()
        if parking_data["parking_status"] == "FULL":
            set_neo_status("steady_red")
        else:
            set_neo_status("steady_green")

        update_lcd_status(parking_data["parking_status"])
        broadcast(json.dumps({"type": "update", "data": parking_data}))
        
        print("[Servo] ✅ 서보 제어 완료")
    except Exception as e:
        print(f"[ERROR] 서보 제어 오류: {e}")
        import traceback
        traceback.print_exc()

async def open_gate_logic(message_lcd):
    """서보 제어 함수를 비동기적으로 실행하는 래퍼입니다.
    하드웨어 제어는 별도 스레드에서 처리되며 이벤트 루프와 분리됩니다.
    """
    loop = asyncio.get_event_loop()
    # 스레드에서 동기 하드웨어 제어 실행
    await loop.run_in_executor(None, execute_servo_gate, message_lcd)


def hardware_loop():
    """초음파 센서를 이용해 차량 입차를 감지하고 빈 자리를 채우는 반복 루프입니다."""
    global server_loop
    print("Hardware Loop Running...")
    # server_loop가 초기화될 때까지 대기
    while server_loop is None:
        time.sleep(0.1)
    
    last_entry_time = 0
    
    while True:
        try:
            dist = jk.sonic_read(13, 12) # [소스 2]
            occupied_count = sum(1 for s in parking_data["spots"] if s["occupied"])

            if dist < 10 and occupied_count < parking_data["max_cars"]:
                current_time = time.time()
                # 중복 입차 방지 (5초 이내 중복 감지 무시)
                if current_time - last_entry_time > 5:
                    # 빈 자리 찾기
                    for spot in parking_data["spots"]:
                        if not spot["occupied"]:
                            spot["occupied"] = True
                            spot["plate"] = generate_plate()
                            spot["entry_time"] = datetime.now().strftime("%H:%M:%S")
                            spot["entry_timestamp"] = time.time()
                            spot["duration"] = "00:00:00"
                            spot["fee"] = 0
                            print(f"[Entry] 입차 감지: {spot['id']} - {spot['plate']} ({spot['entry_time']})")
                            break
                    
                    refresh_parking_status()
                    broadcast(json.dumps({"type": "update", "data": parking_data}))
                    # 서보 제어 예약
                    print("[Servo] 서보 제어 예약: WELCOME!")
                    asyncio.run_coroutine_threadsafe(open_gate_logic("WELCOME!"), server_loop)
                    last_entry_time = current_time

            time.sleep(0.5)
        except Exception as e:
            print(f"[Hardware Error] {e}")
            import traceback
            traceback.print_exc()
            time.sleep(1)

def broadcast(message): # [소스 2]
    """연결된 모든 웹소켓 클라이언트로 메시지를 비동기 전송합니다."""
    if connected_clients:
        asyncio.run_coroutine_threadsafe(send_to_all(message), server_loop)


async def send_to_all(message):
    """모든 연결된 클라이언트에 메시지를 방송 전송하는 코루틴입니다."""
    if connected_clients:
        await asyncio.gather(*[client.send(message) for client in connected_clients])


async def ws_handler(websocket): # [소스 3] 수정
    """웹소켓 클라이언트 연결을 처리하고 출차 요청을 수신하는 핸들러입니다."""
    connected_clients.add(websocket)
    print(f"[WebSocket] 클라이언트 연결: {len(connected_clients)}명")
    try:
        await websocket.send(json.dumps({"type": "init", "data": parking_data}))
        await websocket.send(json.dumps({"type": "update", "data": parking_data}))
        print("[WebSocket] 초기 상태 전송 완료")

        async for message in websocket:
            data = json.loads(message)
            # 11. 웹프론트에서 출차 버튼 클릭 시
            if data.get("type") == "exit_request":
                spot_id = data.get("spot_id")
                print(f"[Exit Request] 출차 요청: {spot_id}")
                
                for spot in parking_data["spots"]:
                    if spot["id"] == spot_id:
                        if spot["entry_timestamp"]:
                            elapsed = time.time() - spot["entry_timestamp"]
                            fee = calculate_fee(elapsed)
                        else:
                            elapsed = 0
                            fee = 0
                        parking_data["total_exited_count"] += 1
                        parking_data["total_revenue"] += fee
                        print(f"[Exit] {spot_id} 출차 - 이용시간 {format_duration(elapsed)}, 요금 {fee}원")
                        spot["occupied"] = False
                        spot["plate"] = ""
                        spot["entry_time"] = ""
                        spot["entry_timestamp"] = None
                        spot["duration"] = "00:00:00"
                        spot["fee"] = 0
                        break
                
                refresh_parking_status()
                broadcast(json.dumps({"type": "update", "data": parking_data}))
                # 12. 출차 시 하드웨어 작동
                print(f"[Servo] 서보 제어 예약: GOOD BYE")
                asyncio.run_coroutine_threadsafe(open_gate_logic("GOOD BYE"), server_loop)
                
    except Exception as e:
        print(f"[WebSocket Error] {e}")
        import traceback
        traceback.print_exc()
    finally:
        connected_clients.discard(websocket)
        print(f"[WebSocket] 클라이언트 연결 해제: {len(connected_clients)}명")

if __name__ == "__main__":
    # 하드웨어 루프 스레드 시작
    hw_thread = threading.Thread(target=hardware_loop, daemon=True)
    hw_thread.start()
    print("[Main] 하드웨어 루프 스레드 시작")

    # 네오픽셀 모니터 스레드 시작
    neo_thread = threading.Thread(target=neo_monitor_loop, daemon=True)
    neo_thread.start()
    print("[Main] 네오픽셀 모니터 스레드 시작")
    
    # WebSocket 서버 설정
    server_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(server_loop)
    start_server = websockets.serve(ws_handler, "127.0.0.1", 8765)
    print("[Main] WebSocket 서버 시작: ws://127.0.0.1:8765")
    
    try:
        server_loop.run_until_complete(start_server)
        print("[Main] 서버 시작 완료. 대기 중...")
        set_neo_status("steady_green")
        update_lcd_status("PARKING OPEN")
        server_loop.run_forever()
    except KeyboardInterrupt:
        print("[Main] 서버 종료")
        server_loop.close()