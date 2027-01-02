from datetime import datetime
import httpx
import logging
from pathlib import Path
from typing import Dict, Any, List
from jinja2 import Environment, FileSystemLoader
from app.core.config import settings

logger = logging.getLogger(__name__)

class EmailService:
    def __init__(self):
        # Cấu hình Jinja2 để load template
        template_dir = Path(__file__).resolve().parents[2] / 'templates' / 'email'
        self.env = Environment(
            loader=FileSystemLoader(str(template_dir)),
            autoescape=True
        )
        self.api_url = "https://api.resend.com/emails"
        self.headers = {
            "Authorization": f"Bearer {settings.MAIL_PASSWORD}", # Dùng API Key từ config
            "Content-Type": "application/json"
        }

    def _render_template(self, template_name: str, context: Dict[str, Any]) -> str:
        """Helper để render HTML từ template file"""
        try:
            template = self.env.get_template(template_name)
            return template.render(**context)
        except Exception as e:
            logger.error(f"Error rendering template {template_name}: {e}")
            raise e

    @staticmethod
    def _resolve_recipient(to_email: str) -> str:
        """Redirect emails to MAIL_SANDBOX_OVERRIDE when sandbox override is configured."""
        override = (settings.MAIL_SANDBOX_OVERRIDE or "").strip()
        if override:
            return override
        return to_email.strip()

    async def _send_via_api(self, to_email: str, subject: str, html_content: str) -> bool:
        """Hàm gửi core sử dụng httpx gọi Resend API"""
        api_key = (settings.MAIL_PASSWORD or "").strip()
        if not api_key:
            logger.error("Cannot send email via Resend API: MAIL_PASSWORD is not configured")
            return False

        resolved_recipient = self._resolve_recipient(to_email)
        payload = {
            "from": f"{settings.MAIL_FROM_NAME} <{settings.MAIL_FROM}>",
            "to": [resolved_recipient],
            "subject": subject,
            "html": html_content
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                response = await client.post(
                    self.api_url,
                    headers=headers,
                    json=payload
                )
                
                if response.status_code in [200, 201]:
                    logger.info(f"Email sent successfully to {resolved_recipient}. ID: {response.json().get('id')}")
                    return True
                else:
                    logger.error(f"Resend API Error {response.status_code}: {response.text}")
                    return False
            except Exception as e:
                logger.error(f"Failed to call Resend API: {e}")
                return False

    async def send_registration_otp_email(
        self,
        email: str,
        full_name: str,
        otp_code: str,
        expires_minutes: int = 10,
    ) -> bool:
        """Send 6-digit registration verification OTP email."""
        template_body = {
            "full_name": full_name,
            "otp_code": otp_code,
            "expires_minutes": expires_minutes,
            "app_name": settings.PROJECT_NAME,
        }
        html_content = self._render_template("otp_register.html", template_body)
        subject = f"{settings.PROJECT_NAME} - Mã xác thực đăng ký tài khoản"
        return await self._send_via_api(email, subject, html_content)

    async def send_password_setup_otp_email(
        self,
        email: str,
        full_name: str,
        otp_code: str,
        expires_minutes: int = 10,
    ) -> bool:
        """Send 6-digit password setup verification OTP email for Google OAuth accounts."""
        template_body = {
            "full_name": full_name,
            "otp_code": otp_code,
            "expires_minutes": expires_minutes,
            "app_name": settings.PROJECT_NAME,
        }
        html_content = self._render_template("otp_password_setup.html", template_body)
        subject = f"{settings.PROJECT_NAME} - Mã xác thực thiết lập mật khẩu"
        return await self._send_via_api(email, subject, html_content)

    async def send_password_reset_email(
        self,
        email: str,
        username: str,
        reset_token: str,
        expires_minutes: int | None = None,
    ) -> bool:
        template_body = {
            "username": username,
            "otp_code": reset_token,
            "expires_minutes": expires_minutes or settings.RESET_TOKEN_EXPIRE_MINUTES or 30,
            "app_name": settings.PROJECT_NAME,
            "current_year": datetime.now().year,
        }
        
        html_content = self._render_template("otp_reset.html", template_body)
        subject = f"{settings.PROJECT_NAME} - Mã đặt lại mật khẩu"
        
        return await self._send_via_api(email, subject, html_content)

    async def send_welcome_email(self, email: str, username: str):
        template_body = {
            "username": username,
            "app_name": settings.PROJECT_NAME,
            "login_url": f"{settings.FRONTEND_URL}/login"
        }
        
        html_content = self._render_template("welcome.html", template_body)
        subject = f"Chào mừng bạn đến với {settings.PROJECT_NAME}"
        
        return await self._send_via_api(email, subject, html_content)

    async def send_account_creation_email(self, user_email: str, fullname: str, password: str, user_role: str):
        template_body = {
            "full_name": fullname,
            "user_email": user_email,
            "raw_password": password,
            "user_role": user_role,
            "app_name": settings.PROJECT_NAME,
            "login_url": f"{settings.FRONTEND_URL}/login",
            "current_year": datetime.now().year,
        }
        
        html_content = self._render_template("user_created.html", template_body)
        subject = "THÔNG BÁO TẠO TÀI KHOẢN MỚI"
        
        return await self._send_via_api(user_email, subject, html_content)

# Initialize service
email_service = EmailService()