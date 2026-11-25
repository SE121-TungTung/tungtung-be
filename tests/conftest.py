# tests/conftest.py
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session


@pytest.fixture
def mock_db_session():
    """Giả lập DB Session"""
    session = MagicMock(spec=Session)
    # Mock chaining query (db.query().filter()...)
    session.query.return_value.filter.return_value = session.query.return_value
    session.query.return_value.options.return_value = session.query.return_value
    session.query.return_value.join.return_value = session.query.return_value
    session.query.return_value.order_by.return_value = session.query.return_value
    return session


@pytest.fixture
def mock_upload_service():
    """Giả lập hàm upload file của Cloudinary"""
    with patch(
        "app.services.test.test.upload_and_save_metadata",
        new=AsyncMock(return_value=MagicMock(file_path="http://mock-url.com/file.mp3")),
    ) as mocked:
        yield mocked


@pytest.fixture
def sample_user_id():
    return uuid4()
