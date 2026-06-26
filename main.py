import json
import logging
from typing import Dict, Set, List
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

# 로그 설정
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("SyncStep")

app = FastAPI(title="실시간 수강생 진도 트래킹 시스템")

# 정적 파일 및 템플릿 설정
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")


# --- 메모리 데이터 모델 정의 ---

class CourseConfig:
    """강의 설정 정보를 관리하는 클래스"""
    def __init__(self):
        self.total_steps: int = 10         # 전체 진도 스텝 수 (기본값 10)
        self.expected_students: int = 5    # 예상 수강생 수 (기본값 5)
        self.current_step: int = 1         # 현재 진행 중인 스텝 번호 (기본값 1)

class Student:
    """수강생 정보를 관리하는 클래스"""
    def __init__(self, nickname: str):
        self.nickname: str = nickname
        self.completed_steps: Set[int] = set() # 완료한 스텝 번호 세트
        self.is_active: bool = True            # 현재 접속 상태 여부


# 전역 메모리 DB
course_config = CourseConfig()
students: Dict[str, Student] = {} # nickname -> Student 객체


# --- 웹소켓 커넥션 매니저 정의 ---

class ConnectionManager:
    """수강생 및 관리자 웹소켓 연결을 관리하는 매니저 클래스"""
    def __init__(self):
        # 닉네임별 수강생 웹소켓 연결 관리
        self.student_connections: Dict[str, WebSocket] = {}
        # 관리자 웹소켓 연결 세트 관리
        self.admin_connections: Set[WebSocket] = set()

    async def connect_student(self, nickname: str, websocket: WebSocket):
        await websocket.accept()
        self.student_connections[nickname] = websocket
        logger.info(f"수강생 연결 성공: {nickname}")

    def disconnect_student(self, nickname: str):
        if nickname in self.student_connections:
            del self.student_connections[nickname]
            logger.info(f"수강생 연결 해제: {nickname}")

    async def connect_admin(self, websocket: WebSocket):
        await websocket.accept()
        self.admin_connections.add(websocket)
        logger.info("관리자 연결 성공")

    def disconnect_admin(self, websocket: WebSocket):
        self.admin_connections.discard(websocket)
        logger.info("관리자 연결 해제")

    async def send_to_student(self, nickname: str, message: dict):
        """특정 수강생에게 메시지 전송"""
        websocket = self.student_connections.get(nickname)
        if websocket:
            try:
                await websocket.send_json(message)
            except Exception as e:
                logger.error(f"{nickname}에게 전송 실패: {e}")

    async def broadcast_to_students(self, message: dict):
        """모든 수강생에게 메시지 전송"""
        for nickname, websocket in list(self.student_connections.items()):
            try:
                await websocket.send_json(message)
            except Exception as e:
                logger.error(f"{nickname} 브로드캐스트 실패: {e}")

    async def broadcast_to_admins(self, message: dict):
        """모든 관리자에게 메시지 전송"""
        for websocket in list(self.admin_connections):
            try:
                await websocket.send_json(message)
            except Exception as e:
                logger.error(f"관리자 브로드캐스트 실패: {e}")


manager = ConnectionManager()


# --- 유틸리티 함수 ---

def get_admin_sync_data() -> dict:
    """관리자 화면에 동기화할 데이터를 가공하여 반환"""
    student_list = []
    for s in students.values():
        student_list.append({
            "nickname": s.nickname,
            "completed_steps": list(s.completed_steps),
            "is_active": s.is_active
        })
    # 닉네임 순으로 정렬하여 뷰 유지
    student_list.sort(key=lambda x: x["nickname"])
    
    return {
        "type": "admin_sync",
        "config": {
            "total_steps": course_config.total_steps,
            "expected_students": course_config.expected_students,
            "current_step": course_config.current_step
        },
        "students": student_list,
        "active_count": sum(1 for s in students.values() if s.is_active)
    }

async def sync_state_to_admins():
    """모든 관리자 브라우저에 실시간 데이터 갱신 알림"""
    await manager.broadcast_to_admins(get_admin_sync_data())


# --- HTTP 라우터 ---

@app.get("/", response_class=HTMLResponse)
async def get_student_page(request: Request):
    """수강생 메인 뷰 (로그인 및 진도 체크)"""
    return templates.TemplateResponse(request=request, name="student.html")

@app.get("/admin", response_class=HTMLResponse)
async def get_admin_page(request: Request):
    """관리자 메인 대시보드 뷰"""
    return templates.TemplateResponse(request=request, name="admin.html")

@app.post("/api/reset")
async def reset_all_data():
    """메모리 데이터 초기화 API (관리자용)"""
    global students
    course_config.current_step = 1
    students.clear()
    
    # 모든 수강생 화면 리셋
    await manager.broadcast_to_students({
        "type": "sync",
        "current_step": course_config.current_step,
        "total_steps": course_config.total_steps,
        "completed": []
    })
    # 관리자 화면 동기화
    await sync_state_to_admins()
    return JSONResponse(content={"status": "success", "message": "모든 데이터가 초기화되었습니다."})


# --- WebSocket 라우터 ---

@app.websocket("/ws/student/{nickname}")
async def websocket_student(websocket: WebSocket, nickname: str):
    """수강생용 실시간 웹소켓 엔드포인트"""
    # 기존 접속 이력이 있다면 활성화 상태로 전환, 없으면 새로 생성
    if nickname in students:
        students[nickname].is_active = True
    else:
        students[nickname] = Student(nickname)

    await manager.connect_student(nickname, websocket)
    
    # 1. 연결 완료 즉시 수강생에게 현재 강의 설정 및 진도 상황 전송
    await websocket.send_json({
        "type": "sync",
        "current_step": course_config.current_step,
        "total_steps": course_config.total_steps,
        "completed": list(students[nickname].completed_steps)
    })
    
    # 2. 관리자 화면에 수강생 접속 상황 갱신
    await sync_state_to_admins()
    
    try:
        while True:
            data = await websocket.receive_text()
            message = json.loads(data)
            
            # 수강생이 현재 문항 '확인' 버튼을 클릭한 경우
            if message.get("type") == "submit_progress":
                step = message.get("step")
                if step is not None:
                    step_val = int(step)
                    students[nickname].completed_steps.add(step_val)
                    
                    # 성공 결과 피드백 전송
                    await websocket.send_json({
                        "type": "submit_success",
                        "step": step_val,
                        "completed": list(students[nickname].completed_steps)
                    })
                    
                    # 관리자 대시보드에 즉각 반영
                    await sync_state_to_admins()
                    
    except WebSocketDisconnect:
        manager.disconnect_student(nickname)
        if nickname in students:
            students[nickname].is_active = False # 비활성 상태로 마킹
        # 관리자 대시보드에 이탈 알림
        await sync_state_to_admins()


@app.websocket("/ws/admin")
async def websocket_admin(websocket: WebSocket):
    """관리자용 실시간 웹소켓 엔드포인트"""
    await manager.connect_admin(websocket)
    
    # 연결 직후 관리자 화면 동기화
    await websocket.send_json(get_admin_sync_data())
    
    try:
        while True:
            data = await websocket.receive_text()
            message = json.loads(data)
            msg_type = message.get("type")
            
            # 1. 강의 설정 변경 (전체 스텝 및 예상 인원 수정)
            if msg_type == "update_config":
                total_steps = message.get("total_steps")
                expected_students = message.get("expected_students")
                
                if total_steps is not None:
                    course_config.total_steps = int(total_steps)
                if expected_students is not None:
                    course_config.expected_students = int(expected_students)
                
                # 수강생들에게 변경된 스텝 정보 동기화
                await manager.broadcast_to_students({
                    "type": "sync_config",
                    "total_steps": course_config.total_steps,
                    "current_step": course_config.current_step
                })
                # 관리자 대시보드 동기화
                await sync_state_to_admins()
            
            # 2. 다음 문항으로 전환 제어
            elif msg_type == "next_step":
                if course_config.current_step < course_config.total_steps:
                    course_config.current_step += 1
                    
                    # 모든 수강생 화면에 문항 전환 및 확인 버튼 재활성화 명령 브로드캐스트
                    await manager.broadcast_to_students({
                        "type": "change_step",
                        "current_step": course_config.current_step
                    })
                    # 관리자 대시보드 동기화
                    await sync_state_to_admins()
            
            # 3. 이전 문항으로 전환 제어
            elif msg_type == "prev_step":
                if course_config.current_step > 1:
                    course_config.current_step -= 1
                    
                    await manager.broadcast_to_students({
                        "type": "change_step",
                        "current_step": course_config.current_step
                    })
                    await sync_state_to_admins()

            # 4. 전체 리셋 제어
            elif msg_type == "reset_all":
                course_config.current_step = 1
                for s in students.values():
                    s.completed_steps.clear()
                    
                await manager.broadcast_to_students({
                    "type": "sync",
                    "current_step": course_config.current_step,
                    "total_steps": course_config.total_steps,
                    "completed": []
                })
                await sync_state_to_admins()
                
    except WebSocketDisconnect:
        manager.disconnect_admin(websocket)
