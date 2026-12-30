# 0027_orders_logistics_events.py
#
# 物流轨迹时间线：orders.logistics_events（JSON，[{time, title, desc}]）
#   · 发货时由 services.transition_order 自动生成「已揽收」节点
#   · 管理员后台「🚚 物流轨迹」追加中间节点（到达分拨中心/派送中/已签收）
#   · 用户确认收货自动生成「已签收」节点
#   · 用户端「我的订单」/ 查订单页渲染时间线
#
# 说明：orders 是 managed=False 的既存表，Django autodetector 会跳过 unmanaged 模型，
# 沿用 0014 / 0026 的既有约定手工写 DDL，并用 information_schema 探测做成幂等，
# 可重复执行不报错。列允许 NULL，老订单行不受影响（应用层 None 按空列表处理）。
from django.db import migrations

TABLE = "orders"
COLUMN = "logistics_events"

ADD_COLUMN_SQL = (
    "ALTER TABLE `orders` "
    "ADD COLUMN `logistics_events` JSON NULL "
    "COMMENT '物流轨迹时间线JSON[{time,title,desc}]'"
)
DROP_COLUMN_SQL = "ALTER TABLE `orders` DROP COLUMN `logistics_events`"


def _has_column(cursor):
    cursor.execute(
        "SELECT COUNT(*) FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s",
        [TABLE, COLUMN],
    )
    return cursor.fetchone()[0] > 0


def forwards(apps, schema_editor):
    cursor = schema_editor.connection.cursor()
    if not _has_column(cursor):
        cursor.execute(ADD_COLUMN_SQL)
        print("  [0027] orders 新增：logistics_events")
    else:
        print("  [0027] orders.logistics_events 已存在，跳过")


def backwards(apps, schema_editor):
    cursor = schema_editor.connection.cursor()
    if _has_column(cursor):
        cursor.execute(DROP_COLUMN_SQL)


class Migration(migrations.Migration):

    dependencies = [
        ("agent", "0026_products_image"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
