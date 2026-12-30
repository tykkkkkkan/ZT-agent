"""pytest 全局配置（在测试模块导入 Django 之前生效）。

为什么需要它：
    测试会主动走到 healthz / test_ai / RAG 等路径，并注入假 key、假数据库、
    故障引擎来验证降级逻辑。这些"预期内的失败"原本会写进 logs/zt_agent.log，
    与真实故障混在一起——曾导致把测试噪音误判成线上 500。

做法：
    把日志目录改到系统临时目录。settings 读取 ZT_LOG_DIR，测试模块才
    setdefault("DJANGO_SETTINGS_MODULE")，因此这里设置的环境变量一定先于
    Django 加载生效。
"""
import os
import tempfile

os.environ.setdefault("ZT_LOG_DIR", os.path.join(tempfile.gettempdir(), "zt-agent-test-logs"))
