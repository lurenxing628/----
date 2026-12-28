import os
from typing import Optional

from flask import Request

from core.models.workbench_table_descriptor import DEFAULT_IMPORT_BYTE_LIMIT

BACKUP_IMPORT_PATH = "/api/workbench/v1/system/backups/import"
BACKUP_MAX_UPLOAD_BYTES = 512 * 1024 * 1024


class ApsRequest(Request):
    @property
    def max_content_length(self) -> Optional[int]:
        if self.method == "POST" and self.path == BACKUP_IMPORT_PATH:
            return BACKUP_MAX_UPLOAD_BYTES
        return super().max_content_length


class Config:
    """应用配置（V1 最终）"""

    # 基础配置
    # 注意：不提供弱默认值（如 "aps-dev-key"）。
    # SECRET_KEY 将由环境变量 SECRET_KEY 或 web.bootstrap.factory.create_app_core() 内的运行时逻辑确保。
    SECRET_KEY = os.environ.get("SECRET_KEY")

    # 应用名（用于日志等）
    APP_NAME = "APS"

    # 日志
    LOG_LEVEL = "INFO"  # DEBUG/INFO/WARNING/ERROR
    LOG_MAX_BYTES = 10 * 1024 * 1024  # 10MB
    LOG_BACKUP_COUNT = 5

    # 备份
    BACKUP_KEEP_DAYS = 7

    # Excel模板：以表描述协议默认上限作为传输层最大值，各表在自身列目录声明更小上限。
    EXCEL_MAX_UPLOAD_BYTES = DEFAULT_IMPORT_BYTE_LIMIT  # 16MB（Excel 文件本体）
    # multipart/form-data 会包含 boundary/header 等额外开销，请求体上限需略大于文件本体上限。
    MAX_CONTENT_LENGTH = EXCEL_MAX_UPLOAD_BYTES + 1 * 1024 * 1024


class DevelopmentConfig(Config):
    DEBUG = True
    LOG_LEVEL = "DEBUG"


class ProductionConfig(Config):
    DEBUG = False
    LOG_LEVEL = "INFO"


config = {
    "development": DevelopmentConfig,
    "production": ProductionConfig,
    "default": DevelopmentConfig,
}
