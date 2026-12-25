from io import BytesIO
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlmodel import Session, SQLModel, create_engine
from sqlalchemy.pool import StaticPool

from app.api import reports
from app.models import AccountWork, DouyinAccount


class AccountWorkExportTests(unittest.TestCase):
    def test_all_works_only_for_selected_account(self):
        engine = create_engine("sqlite://", poolclass=StaticPool,
                               connect_args={"check_same_thread": False})
        self.addCleanup(engine.dispose)
        SQLModel.metadata.create_all(engine)
        with Session(engine) as session:
            session.add(DouyinAccount(id=1, nickname="测试"))
            session.add(AccountWork(account_id=2, item_id="other", create_time=5000))
            session.add_all(AccountWork(account_id=1, item_id=str(7722049168763555091 + i),
                                        create_time=i, desc="=1+1") for i in range(2001))
            session.commit()
        app = FastAPI()
        app.include_router(reports.router)
        with patch.object(reports, "get_session", lambda: Session(engine)), TestClient(app) as client:
            url = "/api/reports/account-works.xlsx?account_id="
            self.assertEqual(client.get(url + "3").status_code, 404)
            response = client.get(url + "1")
        self.assertEqual(response.status_code, 200)
        sheet = load_workbook(BytesIO(response.content)).active
        self.assertEqual(sheet.max_row, 2002)
        self.assertEqual(sheet["D2"].value, "7722049168763557091")
        self.assertEqual(sheet["D2002"].value, "7722049168763555091")
        self.assertEqual(sheet["E2"].data_type, "s")
        self.assertEqual(sheet["N2"].hyperlink.target, "https://www.douyin.com/video/7722049168763557091")
