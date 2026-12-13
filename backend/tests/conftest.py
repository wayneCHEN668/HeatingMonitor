import os
import tempfile

import pytest

# 测试不写入仓库内的 backend/data：知识库的上传文档、数据库文件、密钥都落到临时目录
os.environ.setdefault("HEATNET_DATA_DIR", tempfile.mkdtemp(prefix="heatnet-test-"))

# 测试默认不加载真实向量模型（避免下载与耗时）；向量相关逻辑用测试替身覆盖，真实模型测试在可用时单独运行
os.environ.setdefault("HEATNET_EMBED", "off")

# 设置 HEATNET_TEST_PG_URL（如 postgresql+psycopg://postgres@/heatnet_test?host=/tmp&port=55432）
# 时整套测试跑在 PostgreSQL 上；否则用 SQLite。
PG_URL = os.environ.get("HEATNET_TEST_PG_URL")


@pytest.fixture(scope="module", autouse=True)
def fresh_db(tmp_path_factory):
    """每个测试模块一个全新的数据库，模块之间的业务状态（熔断、指令、工单）互不影响。"""
    if PG_URL:
        from sqlalchemy import create_engine
        from app.db import metadata
        eng = create_engine(PG_URL)
        metadata.drop_all(eng)
        eng.dispose()
        os.environ["HEATNET_DB_URL"] = PG_URL
    else:
        os.environ["HEATNET_DB_URL"] = f"sqlite:///{tmp_path_factory.mktemp('db') / 'heatnet.db'}"
    yield os.environ["HEATNET_DB_URL"]
