import os

from app.database import DB_PATH, init_db, seed_sample_orders


def pytest_sessionstart(session):
    """테스트 시작 전에 orders.db가 없으면 테이블을 만들고 샘플 주문을 넣는다.

    orders.db는 .gitignore 대상이라 CI에는 없다. 주문 Tool 테스트가 실제 DB_PATH를 읽기 때문에 필요하다.
    """
    if not os.path.exists(DB_PATH):
        init_db()
        seed_sample_orders()
