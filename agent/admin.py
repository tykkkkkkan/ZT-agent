"""
agent/admin.py — 注册所有模型到 Django Admin 后台
产品 / 库存 / 订单 / 对话记录 / 用户留言 / 定制需求 / 知识库条目 / 钱包 / 流水

操作方式优化（本轮重点：把「多步点击」压成「一两步」）：
- 订单：列表新增「快速操作」列（发货/取消/退货/撤回），一步进「订单操作页」
  直接填物流公司 + 逐单运单号即可发货——不再需要「先在列表里编辑物流 → 保存
  → 勾选 → 选动作 → 选状态 → 确认」六步；发货页单笔/批量共用。
- 库存：stock/alert_line 支持列表内直接改（批量盘点）；每行「± 调整」弹窗按
  增量即改即生效；补充「预占 / 可用库存」列。
- 留言/定制：行内「标记已读/未读」一键切换；产品：行内「上架/下架」一键切换。
- 后台首页：覆盖 admin/index.html，去掉 Django 默认的「最近动作」面板。
"""
import csv
import json
import logging
import os
import threading
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlencode

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.db.models import Count, F, Q, Sum
from django.db.models.functions import Coalesce
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import escape, format_html
from django.utils.safestring import mark_safe
from unfold.admin import ModelAdmin as _UnfoldModelAdmin

from agent.knowledge_data import invalidate_rag_cache
from agent.models import (
    AgentRun,
    ContactMessage,
    Conversations,
    CustomRequest,
    Inventory,
    KnowledgeChunk,
    MessageFeedback,
    Orders,
    OrderStatus,
    PaymentStatus,
    ProductCoordination,
    Products,
    ReturnStatus,
    Review,
    SupportTicket,
    Transaction,
    TxCategory,
    TxType,
    UserProfile,
    UserTransaction,
    UserTxKind,
    UserWallet,
    Wallet,
)
from agent.services import (
    OrderTransitionError,
    adjust_inventory_stock,
    append_logistics_event,
    manual_wallet_adjust,
    reject_return_request,
    revert_shipped_to_pending,
    transition_order,
)

logger = logging.getLogger(__name__)


def _parse_json_body(request):
    """解析 POST 的 JSON 请求体；非法/unexpected 时返回 None（调用方回 400）。"""
    try:
        data = json.loads(request.body or '{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _post_json_id(request):
    """从 JSON 体里取 id（后台行内快捷操作统一约定字段名 `id`）。"""
    data = _parse_json_body(request)
    if data is None:
        return None, JsonResponse({'success': False, 'message': '请求体必须是 JSON'}, status=400)
    try:
        return int(data.get('id')), None
    except (TypeError, ValueError):
        return None, JsonResponse({'success': False, 'message': '缺少合法的 id'}, status=400)


# ══════════════════════════════════════════════════════════════
# 全局基类：注入「勾选即弹操作浮层」的批量操作弹窗（替代底部下拉+运行）
# ══════════════════════════════════════════════════════════════
class ZYModelAdmin(_UnfoldModelAdmin):
    """所有列表页统一基类：注入批量操作弹窗 + 行内快捷操作 JS/CSS；changelist 标题中文化。"""

    class Media:
        css = {'all': ('admin/zy-admin-ops.css',)}
        js = ('admin/batch_actions.js', 'admin/row_ops.js')

    def changelist_view(self, request, extra_context=None):
        # Django 默认 title 是 "Select <verbose_name> to change" → zh-hans 翻译成
        # 生硬的 "选择 产品 来修改"。直接用 verbose_name_plural 当 title（更自然，且
        # 避免 "订单管理管理" 之类重复）。例如 "产品" / "订单管理" / "用户留言"。
        extra = extra_context or {}
        if not extra.get('title'):
            extra = dict(extra)
            extra['title'] = self.model._meta.verbose_name_plural
        return super().changelist_view(request, extra)


# ══════════════════════════════════════════════════════════════
# 行内「一键开关」列表基类
# ══════════════════════════════════════════════════════════════
class ZYQuickToggleAdmin(ZYModelAdmin):
    """给列表加一列「快速操作」：一键翻转某个布尔字段。

    适合「留言/定制的已读」「产品的上下架」这类高频小操作——
    原来要勾选 → 底部选动作 → 点运行（3 步），现在点一下即改。
    子类只需声明 toggle_field / toggle_url_name / 两个按钮文案。
    """

    toggle_field = ''            # 模型上的布尔字段名，如 'is_read' / 'is_active'
    toggle_url_name = ''         # 该 admin 下的 URL name（须全局唯一）
    toggle_on_label = '开启'      # 当前为 False 时按钮显示（点了变 True）
    toggle_off_label = '关闭'     # 当前为 True 时按钮显示（点了变 False）

    def get_urls(self):
        urls = super().get_urls()
        if not self.toggle_url_name:
            return urls
        custom = [
            path('quick-toggle/', self.admin_site.admin_view(self.quick_toggle_view),
                 name=self.toggle_url_name),
        ]
        return custom + urls

    def quick_toggle_view(self, request):
        """POST JSON {id} → 翻转布尔字段；返回新值供前端提示。"""
        if request.method != 'POST':
            return JsonResponse({'success': False, 'message': '仅支持 POST'}, status=405)
        pk, err = _post_json_id(request)
        if err is not None:
            return err
        obj = self.model.objects.filter(pk=pk).first()
        if obj is None:
            return JsonResponse({'success': False, 'message': '记录不存在'}, status=404)
        new_val = not bool(getattr(obj, self.toggle_field))
        setattr(obj, self.toggle_field, new_val)
        obj.save(update_fields=[self.toggle_field])
        return JsonResponse({
            'success': True,
            'value': new_val,
            'message': f'已{self.toggle_on_label if new_val else self.toggle_off_label}。',
        })

    @admin.display(description='快速操作')
    def quick_ops(self, obj):
        is_on = bool(getattr(obj, self.toggle_field))
        label = f'↩ {self.toggle_off_label}' if is_on else f'✓ {self.toggle_on_label}'
        tone = 'mute' if is_on else 'go'
        return format_html(
            '<button type="button" class="zy-op-btn zy-op-{}"'
            ' data-zy-post="1" data-zy-url="{}" data-zy-id="{}">{}</button>',
            tone, reverse(f'admin:{self.toggle_url_name}'), obj.pk, label,
        )


# ══════════════════════════════════════════════════════════════
# 通用批量动作
# ══════════════════════════════════════════════════════════════
@admin.action(description='✅ 标记为已读')
def mark_as_read(modeladmin, request, queryset):
    n = queryset.update(is_read=True)
    modeladmin.message_user(request, f'已将 {n} 条标记为已读。')


# ══════════════════════════════════════════════════════════════
# 产品管理
# ══════════════════════════════════════════════════════════════
@admin.register(Products)
class ProductsAdmin(ZYQuickToggleAdmin):
    list_display = ('id', 'sku', 'name', 'image_thumb', 'category', 'spec', 'target_fish', 'retail_price',
                    'wholesale_price', 'is_active_display', 'quick_ops')
    # 任务书二·4：分类进搜索与筛选，后台是分类的唯一维护入口
    search_fields = ('sku', 'name', 'category', 'spec', 'description')
    list_filter = ('category', 'target_fish', 'is_active')
    list_editable = ('retail_price', 'wholesale_price')      # 列表内直接改价
    ordering = ('id',)                                       # id 升序（1,2,3...）
    list_per_page = 25
    # 图片：只读预览 + 可编辑的路径字段（image 本身可写，会出现在详情表单里）
    readonly_fields = ('image_preview',)

    # 行内「上架 / 下架」一键切换
    toggle_field = 'is_active'
    toggle_url_name = 'agent_products_quick_toggle'
    toggle_on_label = '上架'
    toggle_off_label = '下架'

    @admin.display(description='在售', boolean=True)
    def is_active_display(self, obj):
        return obj.is_active

    @admin.display(description='图片')
    def image_thumb(self, obj):
        """列表缩略图。没有图就显示「—」，让"哪些商品还没配图"一眼可见。"""
        url = (getattr(obj, 'image', '') or '').strip()
        if not url:
            return format_html('<span style="color:var(--zy-text-mute);">—</span>')
        return format_html(
            '<img src="{}" alt="" loading="lazy" '
            'style="height:34px;width:34px;object-fit:cover;border-radius:6px;'
            'border:1px solid var(--zy-line);">',
            url,
        )

    @admin.display(description='图片预览')
    def image_preview(self, obj):
        url = (getattr(obj, 'image', '') or '').strip()
        if not url:
            return format_html(
                '<span style="color:var(--zy-text-mute);">'
                '未设置 —— 前台会显示品牌占位图（不是错误，只是没有实拍图）</span>'
            )
        return format_html(
            '<img src="{}" alt="" style="max-height:180px;max-width:100%;'
            'border-radius:8px;border:1px solid var(--zy-line);">',
            url,
        )


# ══════════════════════════════════════════════════════════════
# 库存管理 — 状态可视化
# ══════════════════════════════════════════════════════════════
class StockStateFilter(admin.SimpleListFilter):
    """库存状态筛选。

    ⚠️ 口径：一律按**可用库存**（stock − reserved_stock）判定，与
    「数据看板」「营销侧库存健康度」「前台可购性」保持一致。
    原先这里只看 `stock`，于是「总库存 10、已被订单预占 10」的商品
    会被归为"正常"，但前台实际一包都卖不了 —— 典型的口径不一致。
    """
    title = '库存状态'
    parameter_name = 'stock_state'

    def lookups(self, request, model_admin):
        return (('out', '无可用库存(=0)'), ('low', '可用低于预警线'), ('ok', '正常'))

    def queryset(self, request, queryset):
        qs = queryset.annotate(
            _avail=F('stock') - Coalesce(F('reserved_stock'), 0),
        ).filter(stock__isnull=False)
        if self.value() == 'out':
            return qs.filter(_avail__lte=0)
        if self.value() == 'low':
            return qs.filter(alert_line__isnull=False, _avail__gt=0, _avail__lte=F('alert_line'))
        if self.value() == 'ok':
            return qs.filter(alert_line__isnull=False, _avail__gt=F('alert_line'))
        return queryset


class CoordStateFilter(admin.SimpleListFilter):
    """接单状态筛选：快速找出「前台买不了」的商品（含被跨 Agent 暂停的）。"""
    title = '接单状态'
    parameter_name = 'coord_state'

    def lookups(self, request, model_admin):
        return (('paused', '已暂停接单'), ('no_avail', '有总库存但无可用'), ('buyable', '可下单'))

    def _split(self):
        from agent.models import ProductCoordination
        paused_ids = list(ProductCoordination.objects
                          .filter(purchase_paused=True)
                          .values_list('product_id', flat=True))
        return paused_ids

    def queryset(self, request, queryset):
        v = self.value()
        if not v:
            return queryset
        paused_ids = self._split()
        if v == 'paused':
            return queryset.filter(product_id__in=paused_ids)
        if v == 'no_avail':
            return queryset.annotate(
                _avail=F('stock') - Coalesce(F('reserved_stock'), 0),
            ).exclude(product_id__in=paused_ids).filter(_avail__lte=0)
        if v == 'buyable':
            return queryset.annotate(
                _avail=F('stock') - Coalesce(F('reserved_stock'), 0),
            ).exclude(product_id__in=paused_ids).filter(_avail__gt=0)
        return queryset


@admin.register(Inventory)
class InventoryAdmin(ZYModelAdmin):
    """库存管理。

    操作方式优化（原：每条都要点进详情页改数字再保存，太麻烦）：
      1) `stock` / `alert_line` 放进 list_editable → 列表里直接改数字，
         改多行后点一次「保存」即可（批量盘点/一次补多个 SKU 的主路径）；
      2) 每行「± 调整」按钮 → 弹窗输增量（+100 / -20）即改即生效，
         适合日常零散补货，不用进详情页；
      3) 补充「预占库存 / 可用库存」列，避免只看 stock 就误判可卖数量。

    ⚠️ 「接单状态」列（本轮新增，解决"后端有货、前端却买不了"）：
      前端能否购买 = 在售 × 未被跨 Agent 暂停 × 可用库存 > 0。
      原先后台只显示 stock，于是出现"库存 100 却买不了"时无从排查 ——
      实际是营销 Agent 断货时下发的暂停覆盖还挂着（补货后未解除）。
      本列同时给出暂停原因与「是否会随补货自动恢复」，并可一键恢复/暂停接单。
      · list_editable 直接改 stock 时也会触发"补货后自动恢复接单"
        （见 save_model）—— 否则在列表里补货仍会留下死锁。
    """
    list_display = ('id', 'product_name_display', 'stock', 'reserved_display',
                    'available_display', 'alert_line', 'stock_status',
                    'coord_status', 'quick_ops')
    search_fields = ('product__name',)
    list_select_related = ('product',)
    list_filter = (StockStateFilter, CoordStateFilter)
    list_editable = ('stock', 'alert_line')     # 列表内直接改（批量盘点主路径）
    ordering = ('id',)                                       # id 升序
    list_per_page = 25

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path('quick-adjust/', self.admin_site.admin_view(self.quick_adjust_view),
                 name='agent_inventory_quick_adjust'),
            path('coord-toggle/', self.admin_site.admin_view(self.coord_toggle_view),
                 name='agent_inventory_coord_toggle'),
        ]
        return custom + urls

    def save_model(self, request, obj, form, change):
        """列表内直接改 stock 也要走「补货后自动恢复接单」。

        ⚠️ 必须在这里挂钩：`list_editable` 保存的是 ModelForm，**不经过**
        `services.adjust_inventory_stock`，所以"± 调整"弹窗能自动恢复、
        而在列表里直接改数字却不能 —— 那会留下新的死锁。
        """
        old_stock = None
        if change and obj.pk:
            old_stock = Inventory.objects.filter(pk=obj.pk) \
                .values_list('stock', flat=True).first()
        super().save_model(request, obj, form, change)
        increased = (old_stock is None) or ((obj.stock or 0) > (old_stock or 0))
        if increased:
            try:
                from agent.services import auto_resume_stockout_pause
                inv = Inventory.objects.select_related('product').get(pk=obj.pk)
                msg = auto_resume_stockout_pause(inv)
                if msg:
                    self.message_user(request, f'✓ {msg}')
            except Exception:  # noqa: BLE001 — 库存已保存成功，恢复接单失败不该报错
                logger.exception('补货后自动恢复接单失败：inventory=%s', obj.pk)

    def coord_toggle_view(self, request):
        """POST JSON：{id, action: resume|pause, reason, notice} → 恢复/暂停接单。

        「暂停接单」写 manual 原因 → 永不自动解除（质量问题等）；
        「恢复接单」清空覆盖与陈旧的"暂时缺货"提示语。
        """
        if request.method != 'POST':
            return JsonResponse({'success': False, 'message': '仅支持 POST'}, status=405)
        data = _parse_json_body(request)
        if data is None:
            return JsonResponse({'success': False, 'message': '请求体必须是 JSON'}, status=400)

        inv = Inventory.objects.filter(pk=data.get('id')).select_related('product').first()
        if inv is None:
            return JsonResponse({'success': False, 'message': '库存记录不存在'}, status=404)

        from agent.models import ProductCoordination
        action = (data.get('action') or '').strip()
        coord, _created = ProductCoordination.objects.get_or_create(product_id=inv.product_id)
        name = inv.product.name if inv.product else f'#{inv.product_id}'

        if action == 'resume':
            coord.purchase_paused = False
            coord.pause_reason = ''
            coord.customer_notice = ''
            coord.updated_by = f'admin:{request.user.username}'
            coord.save(update_fields=['purchase_paused', 'pause_reason',
                                      'customer_notice', 'updated_by', 'updated_at'])
            return JsonResponse({
                'success': True,
                'message': f'「{name}」已恢复接单，前台即可正常下单。',
                'paused': False,
            })

        if action == 'pause':
            notice = (data.get('notice') or '').strip()[:500]
            coord.purchase_paused = True
            coord.pause_reason = ProductCoordination.PAUSE_MANUAL
            coord.customer_notice = notice or f'「{name}」暂时无法下单，请联系客服。'
            coord.updated_by = f'admin:{request.user.username}'
            coord.save(update_fields=['purchase_paused', 'pause_reason',
                                      'customer_notice', 'updated_by', 'updated_at'])
            return JsonResponse({
                'success': True,
                'message': f'「{name}」已暂停接单（人工，补货不会自动恢复）。',
                'paused': True,
            })

        return JsonResponse({'success': False, 'message': f'不支持的操作：{action}'}, status=400)

    def quick_adjust_view(self, request):
        """POST JSON：{id, delta, note} → 按增量调整库存（正数入库 / 负数出库）。"""
        if request.method != 'POST':
            return JsonResponse({'success': False, 'message': '仅支持 POST'}, status=405)
        data = _parse_json_body(request)
        if data is None:
            return JsonResponse({'success': False, 'message': '请求体必须是 JSON'}, status=400)
        sku_id = data.get('id')
        try:
            delta = int(data.get('delta') or 0)
        except (TypeError, ValueError):
            return JsonResponse({'success': False, 'message': '增减数量必须是整数'}, status=400)
        if delta == 0:
            return JsonResponse({'success': False, 'message': '增减数量不能为 0'}, status=400)
        inv = Inventory.objects.filter(pk=sku_id).select_related('product').first()
        if inv is None:
            return JsonResponse({'success': False, 'message': '库存记录不存在'}, status=404)
        try:
            inv = adjust_inventory_stock(inv, delta, note=(data.get('note') or '').strip())
        except OrderTransitionError as e:
            return JsonResponse({'success': False, 'message': e.message}, status=400)

        # 补货可能顺带解除了"断货暂停"，把这件事告诉操作者，
        # 否则他不知道为什么前台突然能买了（或仍不能买）
        extra = ''
        try:
            from agent.models import ProductCoordination
            coord = ProductCoordination.objects.filter(product_id=inv.product_id).first()
            if coord and coord.purchase_paused:
                extra = ('　⚠️ 该商品当前仍处于「暂停接单」'
                         f'（{"人工暂停" if coord.pause_reason == "manual" else "断货暂停"}），'
                         '前台暂时买不了，可在本页点「恢复接单」。')
        except Exception:  # noqa: BLE001
            pass

        return JsonResponse({
            'success': True,
            'message': f"「{inv.product.name}」库存已{'增加' if delta > 0 else '减少'} "
                       f"{abs(delta)}，现为 {inv.stock} 包。{extra}",
            'stock': inv.stock,
        })

    @admin.display(description='产品名')
    def product_name_display(self, obj):
        return obj.product.name if obj.product else '—'

    @admin.display(description='预占', ordering='reserved_stock')
    def reserved_display(self, obj):
        n = obj.reserved_stock or 0
        if n == 0:
            return format_html('<span style="color:var(--zy-text-mute);">0</span>')
        return format_html('<span style="color:var(--zy-warn);font-weight:600;">{}</span>', n)

    @admin.display(description='可用(=库存-预占)')
    def available_display(self, obj):
        avail = obj.available_stock
        color = 'var(--zy-warn)' if avail <= 0 else 'var(--zy-accent)'
        return format_html('<b style="color:{};">{}</b>', color, avail)

    @admin.display(description='库存状态', ordering='stock')
    def stock_status(self, obj):
        if obj.stock is None or obj.alert_line is None:
            return format_html('<span style="color:var(--zy-text-mute);">—</span>')
        if obj.stock <= 0:
            return format_html('<span style="color:var(--zy-warn);font-weight:600;">● 缺货</span>')
        if obj.stock <= obj.alert_line:
            return format_html('<span style="color:var(--zy-warn);font-weight:600;">● 预警</span>')
        return format_html('<span style="color:var(--zy-accent);font-weight:600;">● 正常</span>')

    # ── 接单状态（跨 Agent 覆盖）──────────────────────────────
    def _coord_map(self):
        """一次性取覆盖表，避免逐行查询（列表页 25 行会变 25 次查询）。"""
        from agent.models import ProductCoordination
        if not hasattr(self, '_coord_cache'):
            self._coord_cache = {c.product_id: c for c in ProductCoordination.objects.all()}
        return self._coord_cache

    @admin.display(description='接单状态')
    def coord_status(self, obj):
        """告诉运营「后台有货，但前台是不是真的能买」。

        这是排查"库存够却买不了"最需要的一列：把前端可购性的三个条件
        （在售 × 未被暂停 × 可用>0）在后台一次显示清楚。
        """
        coord = self._coord_map().get(obj.product_id)
        paused = bool(coord and coord.purchase_paused)
        avail = obj.available_stock

        if not paused and avail > 0:
            return format_html('<span style="color:var(--zy-accent);font-weight:600;">● 可下单</span>')

        if paused:
            why = '人工暂停' if (coord.pause_reason == ProductCoordination.PAUSE_MANUAL) \
                else '断货暂停'
            auto = '' if coord.pause_reason == ProductCoordination.PAUSE_MANUAL \
                else '（补货后自动恢复）'
            tone = 'var(--zy-warn)' if avail > 0 else 'var(--zy-warn)'
            return format_html(
                '<span style="color:{};font-weight:600;">⛔ 暂停接单</span>'
                '<br><span style="color:var(--zy-text-mute);font-size:11.5px;">{} {}</span>',
                tone, why, auto,
            )

        # 未暂停但可用库存为 0
        return format_html(
            '<span style="color:var(--zy-warn);font-weight:600;">⛔ 无可售库存</span>'
            '<br><span style="color:var(--zy-text-mute);font-size:11.5px;">'
            '总库存 {} / 预占 {}，补货后即可下单</span>',
            obj.stock or 0, obj.reserved_stock or 0,
        )

    @admin.display(description='快速操作')
    def quick_ops(self, obj):
        """行内「± 调整」+「恢复/暂停接单」。"""
        name = obj.product.name if obj.product else f'#{obj.product_id}'
        coord = self._coord_map().get(obj.product_id)
        paused = bool(coord and coord.purchase_paused)
        url = reverse('admin:agent_inventory_coord_toggle')

        toggle = format_html(
            '<button type="button" class="zy-op-btn"'
            ' data-zy-coord="1"'
            ' data-zy-url="{}"'
            ' data-zy-id="{}"'
            ' data-zy-name="{}"'
            ' data-zy-action="{}">'
            '{} 接单</button>',
            url, obj.pk, name,
            'resume' if paused else 'pause',
            '恢复' if paused else '暂停',
        )
        return format_html(
            '<div class="zy-op">'
            '<button type="button" class="zy-op-btn zy-op-go"'
            ' data-zy-stock="1"'
            ' data-zy-url="{}"'
            ' data-zy-id="{}"'
            ' data-zy-name="{}"'
            ' data-zy-now="{}">± 调整</button>'
            '{}</div>',
            reverse('admin:agent_inventory_quick_adjust'),
            obj.pk, name, obj.stock or 0,
            toggle,
        )


# ══════════════════════════════════════════════════════════════
# 订单管理 — 导出 + 快捷筛选
# ══════════════════════════════════════════════════════════════
class ShipStateFilter(admin.SimpleListFilter):
    title = '发货状态'
    parameter_name = 'ship'

    def lookups(self, request, model_admin):
        return (('pending', '待发货'), ('shipped', '已发货'))

    def queryset(self, request, queryset):
        if self.value() == 'pending':
            return queryset.filter(status='未发货')
        if self.value() == 'shipped':
            return queryset.filter(status='已发货')
        return queryset


class TodayOrderFilter(admin.SimpleListFilter):
    title = '时间范围'
    parameter_name = 'range'

    def lookups(self, request, model_admin):
        return (('today', '今日'), ('week', '近 7 天'))

    def queryset(self, request, queryset):
        from datetime import datetime, timedelta
        now = datetime.now()
        if self.value() == 'today':
            return queryset.filter(created_at__date=now.date())
        if self.value() == 'week':
            return queryset.filter(created_at__gte=now - timedelta(days=7))
        return queryset


@admin.action(description='⬇️ 导出选中订单为CSV')
def export_orders_csv(modeladmin, request, queryset):
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="orders_export.csv"'
    response.write('\ufeff'.encode('utf-8'))  # BOM，保证 Excel 正确识别中文
    writer = csv.writer(response)
    writer.writerow(['订单号', '客户', '电话', '产品', '数量', '总价', '状态', '物流公司', '运单号', '发货时间', '下单时间'])
    for o in queryset:
        writer.writerow([
            o.order_no, o.customer_name, o.phone, o.product_name,
            o.quantity, o.total_price, o.status,
            o.ship_company or '', o.tracking_no or '',
            o.shipped_at.strftime('%Y-%m-%d %H:%M') if o.shipped_at else '',
            o.created_at.strftime('%Y-%m-%d %H:%M') if o.created_at else '',
        ])
    return response


# 订单操作页支持的 4 个动作：op → 页面文案 + 允许的前置状态
ORDER_ACTIONS = {
    'ship': {
        'title': '📦 订单发货', 'btn': '确认发货', 'done': '发货',
        'from_status': (OrderStatus.PENDING,),
        'hint': '发货会真实扣减库存并自动计入收入流水；物流公司统一选，运单号可逐单填写。',
    },
    'cancel': {
        'title': '❌ 取消订单', 'btn': '确认取消', 'done': '取消',
        'from_status': (OrderStatus.PENDING,),
        'hint': '取消后释放该订单预占的库存；已发货订单请改用「退货」。',
    },
    'return': {
        'title': '↩️ 订单退货', 'btn': '确认退货', 'done': '退货',
        'from_status': (OrderStatus.SHIPPED,),
        'hint': '退货后库存回滚，若已记过收入会自动生成一笔退款冲账。',
    },
    'pending': {
        'title': '↳ 撤回为待发货', 'btn': '确认撤回', 'done': '撤回',
        'from_status': (OrderStatus.SHIPPED,),
        'hint': '把已发货订单退回「待发货」（相当于撤销发货），库存与账目一并回滚。',
    },
    'approve_return': {
        'title': '✓ 同意退货申请', 'btn': '确认同意退货', 'done': '同意退货',
        'from_status': (OrderStatus.RETURNING,),
        'hint': '同意后库存自动回滚、款项原路退回账户；请先与买家确认货品已寄回或达成退款协议。',
    },
    'logistics': {
        'title': '🚚 追加物流轨迹', 'btn': '追加节点', 'done': '追加物流节点',
        'from_status': (OrderStatus.SHIPPED, OrderStatus.COMPLETED),
        'hint': '给已发货订单追加轨迹节点（到达分拨中心 / 派送中 / 已签收等），用户端订单页实时可见。',
    },
    'reject_return': {
        'title': '✕ 拒绝退货申请', 'btn': '确认拒绝', 'done': '拒绝退货',
        'from_status': (OrderStatus.RETURNING,),
        'hint': '拒绝后订单回到「已发货 / 已完成」，可在下方填写拒绝理由告知买家。',
    },
}

# 常用快递公司（下拉选择，减少手打错字；最后一项可用于填其他）
SHIP_COMPANIES = [
    '顺丰速运', '京东物流', '中通快递', '圆通速递', '申通快递', '韵达快递',
    '邮政EMS', '极兔速递', '德邦快递', '安能物流', '其它',
]


@admin.register(Orders)
class OrdersAdmin(ZYModelAdmin):
    """订单管理。

    操作方式优化：原来发一笔货要「在列表里逐格编辑物流公司/运单号 → 点保存
    → 勾选行 → 底部选动作 → 点运行 → 选状态字符串 → 确认」六步。现在：
      · 每行一个「快速操作」列，点「发货」直接进「订单操作页」填物流 → 提交；
      · 勾选多行 → 右下浮层点「📦 发货（下一步填物流）」→ 同一页批量填；
      · 取消 / 退货 / 撤回各自独立入口，不再需要在下拉里挑状态字符串。
    物流信息改为在发货时录入（因此移除 list_editable，列表更干净，
    也避免"改了物流忘记保存"这种隐性坑）。

    详情页（本轮重做）：改造前详情页是**一长串字段平铺**，既看不到
    「这笔订单的钱去了哪」（关联钱包流水）、也看不到「对库存做了什么」，
    更看不到 C 端用户此刻能对这个订单做什么 —— 后台与 C 端「我的订单」
    对同一笔订单的认知因此对不上。现在改为四个只读信息 panel + 字段分组：

        📒 关联资金流水   —— 发货入账 / 退货退款 / 撤回冲账的每一笔
        📦 库存影响       —— 该商品当前 stock / reserved / 可用，以及本单的占用
        🖱 C 端可执行操作 —— 与服务层 `_order_actions` 同源，后台可见用户视角
        ⚡ 订单操作       —— 一键进「订单操作页」完成状态流转

    并且**全部字段只读**：订单是业务凭证，状态必须经 `services.transition_order`
    流转（库存联动 + 自动记账都在那一个事务里）。在详情页直接改 status /
    return_status 会绕过状态机，正是"数据不同步"的温床。
    """

    list_display = ('order_no', 'status_badge', 'pay_badge', 'quick_ops', 'product_name',
                    'customer_name', 'phone', 'quantity', 'total_price',
                    'logistics_display', 'return_display', 'created_at')
    search_fields = ('order_no', 'customer_name', 'phone', 'product_name',
                     'product_sku', 'tracking_no')
    list_filter = (ShipStateFilter, TodayOrderFilter, 'status', 'payment_status',
                   'return_status', 'created_at')
    # 注意：状态一律经 service 层变更（保证库存联动 + 自动记账），因此不放
    # list_editable；发货统一走「订单操作页」。
    date_hierarchy = 'created_at'
    ordering = ('-created_at',)
    list_per_page = 25

    # ── 详情页：字段分组 + 只读 ────────────────────────────────
    fieldsets = (
        ('订单', {
            'fields': ('order_no', 'status_badge', 'created_at', 'updated_at'),
        }),
        ('支付（任务书五·1：未支付不可发货）', {
            'fields': ('payment_status', 'paid_at'),
            'description': (
                '支付状态与订单状态**正交** —— 订单状态表达"货走到哪"，支付状态表达"钱到没到"：'
                '一笔订单可以"已支付但未发货"，也可以"未支付而已取消"。'
                '未支付的订单**不能发货**（发货入口会拦下并提示）；'
                '下单超过预定时间仍未支付，可执行 '
                '<code>python manage.py cancel_unpaid_orders --apply</code> '
                '批量取消并释放其预占库存。'
                '空值 = 支付功能上线前的历史订单（视为已结算，不受上述规则约束）。'
            ),
        }),
        ('客户与归属（C 端「我的订单」的判定依据）', {
            'fields': ('customer_name', 'phone', 'user_link'),
            'description': (
                '「下单用户」是登录后下单写入的强归属凭据；为空表示登录体系上线前下的单，'
                '由 C 端用户在「个人中心」绑定手机号后认领。归属规则与 '
                '/api/me/orders/ 完全一致，后台与前台看到的应是同一批订单。'
            ),
        }),
        ('商品明细（均为下单时快照，不受商品改名影响）', {
            'fields': ('product', 'product_name', 'product_sku',
                       'unit_price', 'quantity', 'total_price'),
        }),
        ('收货与交期（C 端下单界面填写）', {
            'fields': ('address', 'expected_date'),
            'description': (
                '客户在下单界面自行填写并提交（任务书四·4）。发货前请按此地址与期望交期安排；'
                '期望交期留空表示客户未指定，按尽快发货处理。'
            ),
        }),
        ('物流', {
            'fields': ('ship_company', 'tracking_no', 'shipped_at', 'logistics_panel'),
            'description': '物流信息在「发货」时录入并自动生成「已揽收」节点；中间节点用列表「🚚 物流轨迹」追加；如需更正请用「撤回 → 重新发货」。',
        }),
        ('售后与收货闭环', {
            'fields': ('completed_at', 'return_status', 'return_reason',
                       'return_requested_at', 'return_handled_at', 'return_note',
                       'cancelled_at', 'cancel_reason'),
        }),
        ('📒 关联资金流水（发货入账 / 退货退款，自动记账）', {
            'fields': ('wallet_panel',),
        }),
        ('📦 库存影响（与服务层状态机联动）', {
            'fields': ('inventory_panel',),
        }),
        ('🖱 C 端用户可执行的操作（与前台同源）', {
            'fields': ('user_actions_panel',),
        }),
        ('⚡ 订单操作（全部经状态机，含库存联动与自动记账）', {
            'fields': ('ops_panel',),
        }),
    )
    readonly_fields = (
        'order_no', 'status_badge', 'created_at', 'updated_at',
        'customer_name', 'phone', 'user_link',
        'product', 'product_name', 'product_sku', 'unit_price', 'quantity', 'total_price',
        'address', 'expected_date', 'payment_status', 'paid_at',
        'ship_company', 'tracking_no', 'shipped_at', 'logistics_panel',
        'completed_at', 'return_status', 'return_reason', 'return_requested_at',
        'return_handled_at', 'return_note', 'cancelled_at', 'cancel_reason',
        'wallet_panel', 'inventory_panel', 'user_actions_panel', 'ops_panel',
    )

    # ── 详情页信息面板 ─────────────────────────────────────────
    @admin.display(description='订单状态', ordering='status')
    def status_badge(self, obj):
        return self._status_badge_html(obj.status)

    @admin.display(description='下单用户')
    def user_link(self, obj):
        """订单归属账号：点击可跳到该用户，便于核对「为什么这笔没出现在我的订单里」。"""
        if not obj.user_id:
            return format_html(
                '<span style="color:var(--zy-warn);font-weight:600;">未归属账号</span>'
                '<span style="color:var(--zy-text-mute);"> · 历史订单，由 C 端绑定手机号后认领</span>'
            )
        url = reverse('admin:auth_user_change', args=[obj.user_id])
        return format_html(
            '<a href="{}" style="font-weight:600;color:var(--zy-accent);">{}</a>'
            '<span style="color:var(--zy-text-mute);"> · id={}</span>',
            url, obj.user.username, obj.user_id,
        )

    @admin.display(description='关联资金流水')
    def wallet_panel(self, obj):
        """该订单产生的每一笔钱包流水（收入 / 退款 / 冲账），体现"钱从哪来、到哪去"。"""
        txs = list(Transaction.objects.filter(order=obj).order_by('created_at', 'id'))
        head = format_html(
            '<div style="font-size:12.5px;color:var(--zy-text-soft);margin-bottom:6px;">'
            '共 <b>{}</b> 笔流水，净额 <b style="color:{};">{}</b>'
            '（发货自动记「订单收入」，退货/撤回自动记「订单退款」）</div>',
            len(txs),
            'var(--zy-accent)' if obj.status in (OrderStatus.SHIPPED, OrderStatus.COMPLETED) else 'var(--zy-warn)',
            f"{'¥' + str(sum((t.amount if t.tx_type == TxType.INCOME else -t.amount) for t in txs or []))}",
        )
        if not txs:
            return format_html(
                '{}<p style="color:var(--zy-text-mute);padding:6px 0;">'
                '暂无流水 —— 订单发货时才会入账（待发货 / 已取消不产生收入）。</p>',
                head)

        rows = []
        for t in txs:
            sign = '+' if t.tx_type == TxType.INCOME else '−'
            color = 'var(--zy-accent)' if t.tx_type == TxType.INCOME else 'var(--zy-warn)'
            rows.append(format_html(
                '<tr>'
                '<td style="padding:6px 10px;color:var(--zy-text-soft);white-space:nowrap;">{}</td>'
                '<td style="padding:6px 10px;">{}</td>'
                '<td style="padding:6px 10px;text-align:right;font-weight:600;color:{};">{}¥{}</td>'
                '<td style="padding:6px 10px;color:var(--zy-text-soft);">{}</td>'
                '</tr>',
                t.created_at.strftime('%Y-%m-%d %H:%M') if t.created_at else '—',
                t.category,
                color, sign, t.amount,
                t.note or '',
            ))
        return format_html(
            '{}<table style="width:100%;border-collapse:collapse;font-size:12.5px;'
            'background:var(--zy-surface);border:1px solid var(--zy-line);border-radius:8px;overflow:hidden;">'
            '<thead><tr style="background:var(--zy-surface-2);">'
            '<th style="text-align:left;padding:6px 10px;">时间</th>'
            '<th style="text-align:left;padding:6px 10px;">分类</th>'
            '<th style="text-align:right;padding:6px 10px;">金额</th>'
            '<th style="text-align:left;padding:6px 10px;">备注</th>'
            '</tr></thead><tbody>{}</tbody></table>',
            head, mark_safe(''.join(str(r) for r in rows)),
        )

    @admin.display(description='库存影响')
    def inventory_panel(self, obj):
        """该商品当前库存与本单占用，解释"为什么下不了单/发了货库存变多少"。"""
        if not obj.product_id:
            return format_html('<p style="color:var(--zy-text-mute);">该订单未关联商品（历史数据），无库存影响。</p>')
        inv = Inventory.objects.filter(product_id=obj.product_id).first()
        if inv is None:
            return format_html(
                '<p style="color:var(--zy-warn);">商品 #{0} 没有库存记录 —— '
                '下单/发货都会被状态机拒绝，请先到「库存管理」补一行。</p>', obj.product_id)

        qty = obj.quantity or 0
        s = obj.status
        if s == OrderStatus.PENDING:
            effect, color = f'已预占 {qty} 包（发货时真正扣减）', 'var(--zy-warn)'
        elif s in (OrderStatus.SHIPPED, OrderStatus.COMPLETED):
            effect, color = f'已扣减 {qty} 包', 'var(--zy-accent-strong)'
        elif s in (OrderStatus.CANCELLED, OrderStatus.RETURNED):
            effect, color = '库存已回滚（未占用）', 'var(--zy-text-soft)'
        else:   # 退货申请中
            effect, color = '退货申请中，尚未回滚库存（等商家同意才入库）', 'var(--zy-warn)'

        return format_html(
            '<div style="font-size:12.5px;color:var(--zy-text-soft);margin-bottom:6px;">'
            '商品 <b>{}</b> · 本单数量 <b>{}</b> 包 · 本单影响：'
            '<b style="color:{};">{}</b></div>'
            '<table style="width:100%;border-collapse:collapse;font-size:12.5px;'
            'background:var(--zy-surface);border:1px solid var(--zy-line);border-radius:8px;overflow:hidden;">'
            '<thead><tr style="background:var(--zy-surface-2);">'
            '<th style="text-align:left;padding:6px 10px;">现有库存</th>'
            '<th style="text-align:left;padding:6px 10px;">预占</th>'
            '<th style="text-align:left;padding:6px 10px;">可用</th>'
            '<th style="text-align:left;padding:6px 10px;">预警线</th>'
            '<th style="text-align:left;padding:6px 10px;">库存视图</th>'
            '</tr></thead><tbody><tr>'
            '<td style="padding:6px 10px;font-weight:600;">{}</td>'
            '<td style="padding:6px 10px;">{}</td>'
            '<td style="padding:6px 10px;font-weight:600;color:{};">{}</td>'
            '<td style="padding:6px 10px;">{}</td>'
            '<td style="padding:6px 10px;"><a href="{}" style="color:var(--zy-accent);">去库存管理 →</a></td>'
            '</tr></tbody></table>',
            inv.product.name if inv.product else f'#{obj.product_id}',
            qty, color, effect,
            inv.stock or 0,
            inv.reserved_stock or 0,
            'var(--zy-warn)' if (inv.available_stock or 0) <= 0 else 'var(--zy-accent)',
            inv.available_stock,
            inv.alert_line or 0,
            reverse('admin:agent_inventory_changelist') + f'?q={inv.product_id}',
        )

    @admin.display(description='C 端可执行操作')
    def user_actions_panel(self, obj):
        """与 frontend 用的 `_order_actions` 同源 —— 后台直接看到用户此刻能做什么。"""
        from agent.views import _order_actions
        LABELS = {
            'confirm': ('确认收货', 'var(--zy-accent)'),
            'return': ('申请退货', 'var(--zy-warn)'),
            'cancel': ('取消订单', 'var(--zy-text-soft)'),
            'withdraw_return': ('撤销退货申请', 'var(--zy-text-soft)'),
        }
        acts = _order_actions(obj)
        if not acts:
            return format_html(
                '<p style="color:var(--zy-text-mute);">当前状态下 C 端无可用操作（订单已终结或待商家处理）。</p>')
        chips = ''.join(
            f'<span style="display:inline-block;padding:3px 10px;border-radius:6px;'
            f'background:var(--zy-ok-bg);color:{LABELS[a][1]};font-size:12px;font-weight:600;'
            f'margin:0 6px 6px 0;">{LABELS[a][0]}</span>'
            for a in acts if a in LABELS
        )
        return format_html(
            '<div style="font-size:12.5px;color:var(--zy-text-soft);margin-bottom:6px;">'
            '该订单在 C 端「个人中心 → 我的订单」中会显示以下按钮（规则与服务层同源，'
            '后台与前台不会出现"一边能操作一边不能"）：</div>{}',
            mark_safe(chips),
        )

    @admin.display(description='可用操作')
    def ops_panel(self, obj):
        """详情页直接进「订单操作页」——不必退回列表再点行内按钮。"""
        base = reverse('admin:agent_orders_action')
        candidates = {
            OrderStatus.PENDING: [('ship', '📦 发货', 'go'), ('cancel', '✕ 取消', 'danger')],
            OrderStatus.SHIPPED: [('return', '↩ 退货', 'warn'), ('pending', '↳ 撤回为待发货', 'mute')],
            OrderStatus.COMPLETED: [('return', '↩ 退货', 'warn'), ('pending', '↳ 撤回为待发货', 'mute')],
            OrderStatus.RETURNING: [('approve_return', '✓ 同意退货', 'go'),
                                    ('reject_return', '✕ 拒绝退货', 'danger')],
        }.get(obj.status, [])
        if not candidates:
            return format_html(
                '<p style="color:var(--zy-text-mute);">该订单已终结（{}），无可执行操作。</p>', obj.status)
        links = ''.join(
            f'<a class="zy-op-link zy-op-{tone}" data-zy-back="1" '
            f'href="{base}?ids={obj.pk}&op={op}" '
            f'style="display:inline-block;margin:0 8px 8px 0;padding:6px 14px;border-radius:8px;'
            f'font-size:13px;font-weight:600;text-decoration:none;'
            f'background:{bg};color:{fg};">{label}</a>'
            for op, label, tone in candidates
            for bg, fg in [{
                'go': ('var(--zy-accent)', 'var(--zy-accent-on)'),
                'danger': ('var(--zy-danger-bg)', 'var(--zy-danger)'),
                'warn': ('var(--zy-warn-bg)', 'var(--zy-warn)'),
                'mute': ('var(--zy-surface-2)', 'var(--zy-text-soft)'),
            }[tone]]
        )
        return format_html(
            '<div style="font-size:12.5px;color:var(--zy-text-soft);margin-bottom:8px;">'
            '所有操作都会经 <code>services.transition_order</code> 执行，'
            '在同一事务内完成「改状态 + 动库存 + 记账」。</div>{}',
            mark_safe(links),
        )

    @staticmethod
    def _status_badge_html(status):
        # 颜色语义（极简体系下，颜色只承担三件事）：
        #   暖褐 = 等我处理　湖青 = 进行中　中性 = 终态　红 = 售后逆向
        style_map = {
            '未发货': ('var(--zy-warn-bg)', 'var(--zy-warn)', '● 待发货'),
            '已发货': ('var(--zy-accent-soft)', 'var(--zy-accent)', '● 已发货'),
            '已完成': ('var(--zy-surface-2)', 'var(--zy-text-soft)', '● 已完成'),
            '退货申请中': ('var(--zy-danger-bg)', 'var(--zy-danger)', '● 退货申请中'),
            '已取消': ('var(--zy-surface-2)', 'var(--zy-text-mute)', '● 已取消'),
            '已退货': ('var(--zy-surface-2)', 'var(--zy-danger)', '● 已退货'),
        }
        bg, fg, label = style_map.get(status, ('var(--zy-surface-2)', 'var(--zy-text-mute)', status or '—'))
        return format_html(
            '<span style="display:inline-block;padding:2px 9px;border-radius:6px;'
            'border:1px solid color-mix(in srgb,currentColor 22%,transparent);'
            'background:{};color:{};font-size:12px;font-weight:500;white-space:nowrap;">{}</span>',
            bg, fg, label,
        )

    @admin.display(description='支付状态', ordering='payment_status')
    def pay_badge(self, obj):
        """支付状态徽标（任务书五·1）。

        「未支付」用暖色高亮 —— 它是**需要运营动作**的状态（拦截发货 + 会被超时取消），
        而不是一个安静的展示字段。空值单独标注为「历史订单」，避免和"未支付"混淆。
        """
        style_map = {
            PaymentStatus.UNPAID:   ('var(--zy-warn-bg)', 'var(--zy-warn)', '● 未支付'),
            PaymentStatus.PAID:     ('var(--zy-accent-soft)', 'var(--zy-accent)', '● 已支付'),
            PaymentStatus.REFUNDED: ('var(--zy-surface-2)', 'var(--zy-text-soft)', '● 已退款'),
        }
        value = getattr(obj, 'payment_status', '') or ''
        if value in style_map:
            bg, fg, label = style_map[value]
        else:
            bg, fg, label = 'var(--zy-surface-2)', 'var(--zy-text-mute)', '— 历史订单'
        return format_html(
            '<span style="display:inline-block;padding:2px 9px;border-radius:6px;'
            'border:1px solid color-mix(in srgb,currentColor 22%,transparent);'
            'background:{};color:{};font-size:12px;font-weight:500;white-space:nowrap;">{}</span>',
            bg, fg, label,
        )

    # ── 行内「快速操作」列 ────────────────────────────────────
    @admin.display(description='快速操作')
    def quick_ops(self, obj):
        base = reverse('admin:agent_orders_action')

        def link(op, label, tone):
            return (
                f'<a class="zy-op-link zy-op-{tone}" data-zy-back="1" '
                f'href="{base}?ids={obj.pk}&op={op}">{label}</a>'
            )

        if obj.status == OrderStatus.PENDING:
            html = link('ship', '📦 发货', 'go') + link('cancel', '✕ 取消', 'danger')
        elif obj.status == OrderStatus.SHIPPED:
            html = (link('logistics', '🚚 物流轨迹', 'go') + link('return', '↩ 退货', 'warn')
                    + link('pending', '↳ 撤回', 'mute'))
        elif obj.status == OrderStatus.RETURNING:
            # 用户已提交退货申请（return_status=待审核）：商家一键同意/拒绝
            html = link('approve_return', '✓ 同意退货', 'go') + link('reject_return', '✕ 拒绝', 'danger')
        else:
            html = '<span class="zy-op-none">—</span>'
        return format_html('<div class="zy-op">{}</div>', mark_safe(html))

    @admin.display(description='物流轨迹时间线')
    def logistics_panel(self, obj):
        events = list(getattr(obj, 'logistics_events', None) or [])
        if not events:
            return format_html('<span style="color:var(--zy-text-mute);">暂无轨迹节点（发货后自动生成「已揽收」）</span>')
        rows = ''.join(
            '<div style="padding:4px 0;border-bottom:1px dashed var(--zy-border,#e5e0d0);">'
            f'<b>{e.get("title", "")}</b> '
            f'<span style="color:var(--zy-text-mute);font-size:12px;">{e.get("time", "")}</span>'
            + (f'<div style="font-size:12.5px;">{e.get("desc", "")}</div>' if e.get('desc') else '')
            + '</div>'
            for e in reversed(events) if isinstance(e, dict)
        )
        return format_html('<div>{}</div>', mark_safe(rows))

    @admin.display(description='物流信息')
    def logistics_display(self, obj):
        """把「物流公司 + 运单号 + 发货时间」合成一列，省掉两列宽度（少横向滚动）。"""
        company = obj.ship_company or ''
        tracking = obj.tracking_no or ''
        if not company and not tracking:
            return format_html('<span style="color:var(--zy-text-mute);">—</span>')
        suffix = format_html(
            '<span style="color:var(--zy-text-mute);font-size:11.5px;"> · {}</span>',
            obj.shipped_at.strftime('%m-%d %H:%M'),
        ) if obj.shipped_at else ''
        return format_html(
            '{}<br><span style="font-family:ui-monospace,Menlo,monospace;font-size:12px;'
            'color:var(--zy-accent);">{}</span>{}',
            company or '—', tracking or '—', suffix,
        )

    @admin.display(description='退货申请')
    def return_display(self, obj):
        """把用户的退货申请（状态 + 理由 + 申请时间）合成一列，让商家一眼看到待处理请求。"""
        if not obj.return_status:
            return format_html('<span style="color:var(--zy-text-mute);">—</span>')
        reason = (obj.return_reason or '').strip()
        requested = obj.return_requested_at.strftime('%m-%d %H:%M') if obj.return_requested_at else ''
        color = {
            ReturnStatus.PENDING: ('var(--zy-danger-bg)', 'var(--zy-danger)'),
            ReturnStatus.APPROVED: ('var(--zy-accent-soft)', 'var(--zy-accent)'),
            ReturnStatus.REJECTED: ('var(--zy-surface-2)', 'var(--zy-text-soft)'),
        }.get(obj.return_status, ('var(--zy-surface-2)', 'var(--zy-text-mute)'))
        bg, fg = color
        badge = format_html(
            '<span style="display:inline-block;padding:2px 9px;border-radius:6px;'
            'border:1px solid color-mix(in srgb,currentColor 22%,transparent);'
            'background:{};color:{};font-size:11.5px;font-weight:500;">{}</span>',
            bg, fg, obj.return_status,
        )
        if reason:
            badge = format_html('{}<br><span style="font-size:12px;color:var(--zy-text-soft);">{}</span>', badge, reason)
        if requested:
            badge = format_html('{}<br><span style="font-size:11px;color:var(--zy-text-mute);">{} 申请</span>', badge, requested)
        if obj.return_note:
            badge = format_html('{}<br><span style="font-size:11px;color:var(--zy-warn);">处理：{}</span>', badge, obj.return_note)
        return badge

    # ── 订单操作页（发货 / 取消 / 退货 / 撤回 四合一） ──────────
    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path('action/', self.admin_site.admin_view(self.order_action_view),
                 name='agent_orders_action'),
        ]
        return custom + urls

    @staticmethod
    def _back_url(request):
        """操作完成后回到"带筛选条件的列表"，避免用户筛了一半又被打回全量列表。"""
        if request.method == 'GET':
            qs = request.GET.urlencode()
            # 行内按钮的链接里带了 ids/op/back 三个控制参数，回跳链接只保留真正的筛选条件
            qs = '&'.join(p for p in qs.split('&')
                          if not p.startswith(('ids=', 'op=', 'back=')))
        else:
            qs = request.POST.get('back', '') or request.GET.urlencode()
        qs = (qs or '').lstrip('?').replace('\n', '').replace('\r', '')
        base = reverse('admin:agent_orders_changelist')
        return f'{base}?{qs}' if qs else base

    def order_action_view(self, request):
        """统一订单操作页：单笔（列表行内按钮）与批量（勾选后 action）共用。"""
        from django.shortcuts import render

        op = (request.POST.get('op') or request.GET.get('op') or '').strip()
        meta = ORDER_ACTIONS.get(op)
        back_url = self._back_url(request)
        if meta is None:
            self.message_user(request, '未知的订单操作。', level='ERROR')
            return HttpResponseRedirect(back_url)

        ids_raw = request.POST.get('ids') or request.GET.get('ids', '')
        id_list = [int(x) for x in ids_raw.split(',') if x.strip().isdigit()]
        orders = list(Orders.objects.filter(pk__in=id_list).order_by('created_at'))
        if not orders:
            self.message_user(request, '未选中任何订单。', level='WARNING')
            return HttpResponseRedirect(back_url)

        if request.method == 'POST':
            ship_company = (request.POST.get('ship_company') or '').strip()
            tracking_all = (request.POST.get('tracking_all') or '').strip()
            reason = (request.POST.get('cancel_reason') or '').strip()

            ok, fail, msgs = 0, 0, []
            for order in orders:
                try:
                    if op == 'ship':
                        tracking = tracking_all or (request.POST.get(f'tracking_{order.pk}') or '').strip()
                        if not ship_company:
                            raise OrderTransitionError('请先选择物流公司', code='ship_company_required')
                        if not tracking:
                            raise OrderTransitionError('请填写运单号', code='tracking_required')
                        transition_order(order, to_status=OrderStatus.SHIPPED,
                                         ship_company=ship_company, tracking_no=tracking)
                    elif op == 'logistics':
                        title = (request.POST.get('logistics_title') or '').strip()
                        desc = (request.POST.get('logistics_desc') or '').strip()
                        if not title:
                            raise OrderTransitionError('请填写轨迹节点标题', code='logistics_title_required')
                        if order.status not in (OrderStatus.SHIPPED, OrderStatus.COMPLETED):
                            raise OrderTransitionError('只有已发货订单才能追加物流轨迹', code='invalid_transition')
                        append_logistics_event(order, title, desc)
                        order.save(update_fields=['logistics_events', 'updated_at'])
                    elif op == 'cancel':
                        transition_order(order, to_status=OrderStatus.CANCELLED,
                                         cancel_reason=reason or '管理员取消')
                    elif op == 'return':
                        transition_order(order, to_status=OrderStatus.RETURNED,
                                         cancel_reason=reason or '管理员退货')
                    elif op == 'approve_return':
                        # 用户退货申请 → 同意：库存回滚 + 自动退款（与服务端一致）
                        transition_order(order, to_status=OrderStatus.RETURNED,
                                         operator=request.user,
                                         cancel_reason=reason or '同意退货申请')
                    elif op == 'reject_return':
                        # 用户退货申请 → 拒绝：回到原状态并记录理由
                        reject_return_request(order, reason=reason, operator=request.user)
                    else:   # pending：已发货 → 待发货（库存回滚 + 自动冲账）
                        revert_shipped_to_pending(order, operator=request.user)
                    ok += 1
                except OrderTransitionError as e:
                    fail += 1
                    msgs.append(f'✗ {order.order_no}：{e.message}')
                except Exception as e:  # noqa: BLE001
                    fail += 1
                    msgs.append(f'✗ {order.order_no}：{e}')

            if ok:
                self.message_user(
                    request,
                    f'✓ 已{meta["done"]} {ok} 笔订单' + (f'，{fail} 笔失败。' if fail else '。'),
                )
            elif not fail:
                self.message_user(request, '没有需要处理的订单。', level='WARNING')
            for m in msgs[:10]:
                self.message_user(request, m, level='ERROR')
            return HttpResponseRedirect(back_url)

        return render(request, 'admin/orders_action.html', {
            **self.admin_site.each_context(request),
            'title': meta['title'],
            'op': op,
            'meta': meta,
            'orders': orders,
            # 状态不符合前置条件的挑出来在页面上提示，避免"点了才发现不行"
            'bad_orders': [o for o in orders if o.status not in meta['from_status']],
            'ship_companies': SHIP_COMPANIES,
            'ids': ','.join(str(o.pk) for o in orders),
            'back_qs': back_url.split('?', 1)[1] if '?' in back_url else '',
            'back_url': back_url,
        })

    # ── 批量动作 ──────────────────────────────────────────────
    actions = ['ship_selected', 'cancel_selected', 'return_selected',
               'reset_pending_selected', export_orders_csv]

    def _bulk_transition(self, request, queryset, to_status, **fixed_kwargs):
        """批量状态机：逐单走 service.transition_order（每单独立事务）。"""
        ok, fail = 0, 0
        msgs = []
        for order in queryset:
            kwargs = dict(fixed_kwargs)
            if to_status == '已发货':
                kwargs.setdefault('ship_company', order.ship_company or '')
                kwargs.setdefault('tracking_no', order.tracking_no or '')
            try:
                transition_order(order, to_status=to_status, **kwargs)
                ok += 1
            except OrderTransitionError as e:
                fail += 1
                msgs.append(f"  ✗ {order.order_no}: {e.message}")
        if ok:
            self.message_user(request, f"✓ 成功 {ok} 个 / 失败 {fail} 个")
        if msgs:
            self.message_user(request, "\n".join(msgs[:10]), level='WARNING')

    @admin.action(description='📦 发货（下一步填物流）')
    def ship_selected(self, request, queryset):
        """跳转到发货页统一填物流公司 + 逐单运单号（不再要求先改列表里的字段）。"""
        ids = ','.join(str(pk) for pk in queryset.values_list('pk', flat=True))
        if not ids:
            self.message_user(request, '请先勾选订单。', level='WARNING')
            return None
        url = reverse('admin:agent_orders_action') + f'?ids={ids}&op=ship'
        back = request.GET.urlencode()
        if back:
            url += f'&{back}'
        return HttpResponseRedirect(url)

    @admin.action(description='❌ 取消订单（释放预占库存）')
    def cancel_selected(self, request, queryset):
        self._bulk_transition(request, queryset, '已取消', cancel_reason='管理员取消')

    @admin.action(description='↩️ 退货（库存回滚）')
    def return_selected(self, request, queryset):
        self._bulk_transition(request, queryset, '已退货', cancel_reason='管理员退货')

    @admin.action(description='↳ 撤回为待发货（回滚库存 + 冲账）')
    def reset_pending_selected(self, request, queryset):
        ok, fail, msgs = 0, 0, []
        for order in queryset:
            try:
                revert_shipped_to_pending(order, operator=request.user)
                ok += 1
            except OrderTransitionError as e:
                fail += 1
                msgs.append(f'✗ {order.order_no}：{e.message}')
        if ok:
            self.message_user(request, f'✓ 已撤回 {ok} 笔订单'
                                       + (f'，{fail} 笔失败。' if fail else '。'))
        for m in msgs[:10]:
            self.message_user(request, m, level='ERROR')


# ══════════════════════════════════════════════════════════════
# 对话记录
# ══════════════════════════════════════════════════════════════
@admin.register(Conversations)
class ConversationsAdmin(ZYModelAdmin):
    list_display = ('id', 'session_id', 'role', 'short_content', 'created_at')
    search_fields = ('session_id', 'content')
    list_filter = ('role',)
    date_hierarchy = 'created_at'
    list_per_page = 50
    ordering = ('id',)                                       # id 升序

    @admin.display(description='内容预览')
    def short_content(self, obj):
        return (obj.content[:80] + '…') if obj.content and len(obj.content) > 80 else obj.content


# ══════════════════════════════════════════════════════════════
# 对话调用链（trace）—— 「慢在哪、贵在哪」的答案在这里
# ══════════════════════════════════════════════════════════════
@admin.register(AgentRun)
class AgentRunAdmin(ZYModelAdmin):
    """一轮对话一行的执行轨迹：几轮 ReAct、调了谁、各花多久、多少 token。

    设计取向：**只读**。trace 是观测数据的快照，能改就失去"当时到底发生了什么"
    的意义；要清理用底部 action 按时间清，不在详情页手工编辑。
    列表按时间倒序 —— 排查时永远先看最近一次。
    """

    list_display = ('created_at', 'session_link', 'status_badge', 'steps',
                    'tool_summary', 'token_display', 'duration_display', 'message_preview')
    list_filter = ('status', 'rag_backend', 'created_at')
    search_fields = ('session_id', 'user_message')
    date_hierarchy = 'created_at'
    list_per_page = 30
    ordering = ('-created_at',)
    list_display_links = ('created_at',)
    actions = ('purge_old_runs',)

    readonly_fields = ('summary_panel', 'timeline_panel', 'sources_panel', 'error',
                       'session_id', 'user_id', 'user_message', 'answer_chars',
                       'status', 'steps', 'tool_ms', 'llm_calls', 'llm_ms',
                       'prompt_tokens', 'completion_tokens', 'total_tokens',
                       'duration_ms', 'model', 'rag_backend', 'created_at')

    fieldsets = (
        ('这一轮问的什么', {
            'fields': ('session_id', 'user_id', 'user_message', 'created_at'),
        }),
        ('总览', {'fields': ('summary_panel',)}),
        ('调用链瀑布', {
            'fields': ('timeline_panel',),
            'description': '每一段是一次 LLM 调用或一次工具执行，长度按耗时占比绘制；'
                           '同一轮里工具串行执行，所以顺序即真实顺序。',
        }),
        ('引用来源', {'fields': ('sources_panel',)}),
        ('异常', {'fields': ('error',)}),
    )

    # ── 权限：只读 ─────────────────────────────────────────────
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        # 允许打开详情（否则点不进去），但不允许改字段（全部 readonly）
        return False if obj is None else True

    def has_delete_permission(self, request, obj=None):
        return True

    # ── 列表列 ─────────────────────────────────────────────────
    @admin.display(description='会话', ordering='session_id')
    def session_link(self, obj):
        """点会话号 → 跳到对话记录里这个 session 的全部消息（追问上下文就在这里）。"""
        if not obj.session_id:
            return '—'
        url = reverse('admin:agent_conversations_changelist') + f'?q={obj.session_id}'
        return format_html(
            '<a href="{}" title="查看该会话的全部消息">{}</a>',
            url, obj.session_id[:8],
        )

    @admin.display(description='结果', ordering='status')
    def status_badge(self, obj):
        # 状态色遵循后台约定：湖青=正常 / 暖褐=需要留意 / 红=出错
        cls = {
            AgentRun.RunStatus.OK: 'zy-badge zy-badge-ok',
            AgentRun.RunStatus.EMPTY: 'zy-badge zy-badge-warn',
            AgentRun.RunStatus.MAX_STEPS: 'zy-badge zy-badge-warn',
            AgentRun.RunStatus.ERROR: 'zy-badge zy-badge-bad',
        }.get(obj.status, 'zy-badge zy-badge-warn')
        return format_html('<span class="{}">{}</span>', cls, obj.get_status_display())

    @admin.display(description='工具调用')
    def tool_summary(self, obj):
        names = obj.tool_names
        if not names:
            return '—'
        return mark_safe(' → '.join(names[:4]) + ('…' if len(names) > 4 else ''))

    @admin.display(description='tokens', ordering='total_tokens')
    def token_display(self, obj):
        if not obj.total_tokens:
            return '—'
        return f'{obj.total_tokens}'

    @admin.display(description='耗时', ordering='duration_ms')
    def duration_display(self, obj):
        return f'{obj.duration_ms} ms'

    @admin.display(description='用户输入')
    def message_preview(self, obj):
        text = (obj.user_message or '').replace('\n', ' ')
        return (text[:28] + '…') if len(text) > 28 else text

    # ── 详情面板 ───────────────────────────────────────────────
    @admin.display(description='这一轮的账')
    def summary_panel(self, obj):
        if not obj or not obj.pk:
            return '—'
        kpis = [
            (f'{obj.duration_seconds:.2f}s', '总耗时'),
            (str(obj.steps), 'ReAct 轮次'),
            (str(obj.llm_calls), 'LLM 调用'),
            (str(obj.tool_count), '工具调用'),
            (str(obj.total_tokens or '—'), 'tokens'),
            (f'{obj.llm_ms} / {obj.tool_ms}', 'LLM / 工具 (ms)'),
        ]
        cells = ''.join(
            format_html('<div class="zy-trace-kpi"><b>{}</b><span>{}</span></div>', v, k)
            for v, k in kpis
        )
        note = ''
        if obj.prompt_tokens or obj.completion_tokens:
            note = format_html(
                '<p class="zy-trace-note">prompt {} / completion {} · 模型 {}</p>',
                obj.prompt_tokens, obj.completion_tokens, obj.model or '—',
            )
        else:
            # 端点未返回 usage 时如实说明，不伪装成 0 消耗
            note = format_html(
                '<p class="zy-trace-note">该端点未返回 token 用量（模型 {}）</p>',
                obj.model or '—',
            )
        return format_html('<div class="zy-trace-summary">{}</div>{}', mark_safe(cells), note)

    @admin.display(description='调用链')
    def timeline_panel(self, obj):
        if not obj or not obj.pk:
            return '—'
        steps = obj.timeline if isinstance(obj.timeline, list) else []
        if not steps:
            return '这一轮没有产生步骤（可能是安全拦截或直接返回）。'
        total = max(obj.duration_ms or 1, 1)
        rows = []
        for s in steps:
            if not isinstance(s, dict):
                continue
            ms = int(s.get('ms') or 0)
            # 最小 1.5% 宽：几十毫秒的工具在 2 秒的对话里否则完全看不见
            width = max(ms / total * 100, 1.5)
            if s.get('kind') == 'llm':
                name = f"LLM · 第 {s.get('step')} 轮"
                bar = 'zy-trace-bar zy-trace-bar-llm'
                meta = (f"{ms} ms · prompt {s.get('prompt_tokens', 0)} / "
                        f"completion {s.get('completion_tokens', 0)} tokens")
            else:
                ok = s.get('ok', True)
                name = f"{s.get('name') or '工具'}{'' if ok else '（失败）'}"
                bar = 'zy-trace-bar zy-trace-bar-tool' if ok else 'zy-trace-bar zy-trace-bar-bad'
                meta = f"{ms} ms · 返回 {s.get('result_chars', 0)} 字"
                args = s.get('args')
                if isinstance(args, dict) and args:
                    shown = ', '.join(f'{k}={v}' for k, v in list(args.items())[:2])
                    meta += f' · {shown}'
            rows.append(format_html(
                '<div class="zy-trace-row">'
                '<div class="zy-trace-name" title="{}">{}</div>'
                '<div class="zy-trace-track"><span class="{}" style="width:{}"></span></div>'
                '<div class="zy-trace-meta">{}</div>'
                '</div>',
                name, name, bar,
                # format_html 的占位符不能带格式规格（{:.2f} 会对 SafeString 调 format 报错），
                # 所以先在普通字符串里算好再传进去
                f'{width:.2f}%',
                meta,
            ))
        return format_html('<div class="zy-trace">{}</div>', mark_safe(''.join(rows)))

    @admin.display(description='引用来源')
    def sources_panel(self, obj):
        if not obj or not obj.pk:
            return '—'
        sources = obj.sources if isinstance(obj.sources, list) else []
        if not sources:
            return '这一轮没有检索知识库（或未命中）。'
        rows = ''.join(
            format_html(
                '<li><b>{}</b> <span class="zy-trace-note">相关度 {}</span></li>',
                s.get('title') or '—', s.get('score'),
            )
            for s in sources if isinstance(s, dict)
        )
        return format_html('<ul class="zy-trace-sources">{}</ul>', mark_safe(rows))

    # ── 清理 ───────────────────────────────────────────────────
    @admin.action(description='清理 30 天前的调用链')
    def purge_old_runs(self, request, queryset):
        cutoff = timezone.now() - timedelta(days=30)
        deleted, _ = AgentRun.objects.filter(created_at__lt=cutoff).delete()
        self.message_user(request, f'已清理 {deleted} 条 30 天前的调用链。')


# ══════════════════════════════════════════════════════════════
# 回答反馈 —— 从「用户点👎」到「知识库补上一条」的闭环
# ══════════════════════════════════════════════════════════════
# 为什么这一页值得单独做：
# 「我有 RAG」到「我的 RAG 在被差评后变得更准」是一条完整的运营链路，
# 而链路的每一环都需要一个落点 —— 用户在气泡下面点一下 → 服务端留档
# → 运营在后台看到「这句话为什么答歪了」（当时的来源还在）→ 一键去补条目。
# 少了任何一环，反馈就只是数据库里一堆没人看的 -1。
@admin.action(description='✅ 标记为已处理')
def mark_feedback_handled(modeladmin, request, queryset):
    n = queryset.filter(handled=False).update(handled=True)
    modeladmin.message_user(request, f'已把 {n} 条反馈标记为已处理。')


@admin.action(description='↩️ 撤销「已处理」')
def unmark_feedback_handled(modeladmin, request, queryset):
    n = queryset.filter(handled=True).update(handled=False)
    modeladmin.message_user(request, f'已撤销 {n} 条反馈的处理标记。')


@admin.register(MessageFeedback)
class MessageFeedbackAdmin(ZYModelAdmin):
    """用户对 AI 回答的评价清单 —— 差评就是待补的知识盲区清单。

    设计取向：**反馈内容只读，只有「处理」可写**。
    rating / question / answer / sources 是用户当时看到的东西的快照，
    后台能改就失去"用户到底看到了什么"的意义；运营要写的只有
    handled 与 handled_note（"补了哪条""为什么不是知识库的问题"）。
    """

    # 列表页顶部的 KPI 条（Unfold 支持 list_before_template，含完整上下文）
    list_before_template = 'admin/feedback_list_banner.html'

    list_display = ('created_at', 'rating_badge', 'reason_display',
                    'question_preview', 'recall_state', 'handled_badge', 'kb_link')
    list_filter = ('rating', 'handled', 'created_at')
    search_fields = ('question', 'answer', 'comment', 'reason', 'session_id')
    date_hierarchy = 'created_at'
    list_per_page = 30
    ordering = ('-created_at',)
    list_display_links = ('created_at',)
    actions = (mark_feedback_handled, unmark_feedback_handled)

    readonly_fields = ('rating_display', 'session_id', 'message_id', 'user_id',
                       'created_at', 'qa_panel', 'sources_panel', 'conversation_link')

    fieldsets = (
        ('这条反馈', {
            'fields': ('rating_display', 'created_at', 'session_id', 'message_id'),
        }),
        ('当时的一问一答', {
            'fields': ('qa_panel',),
            'description': '这是用户当时看到的原文快照，不随后续数据变化。',
        }),
        ('当时的引用来源', {
            'fields': ('sources_panel',),
            'description': '它区分了两种完全不同的差评：'
                           '<b>一条来源都没有</b> = 知识库确实缺这条；'
                           '<b>有来源但答歪了</b> = 条目在，是切分/表述/模型没用好。'
                           '两者的修法不一样，所以必须留下来源。',
        }),
        ('处理', {
            'fields': ('handled', 'handled_note'),
            'description': '补完知识库后勾上，并在这里记一句「补了哪条」——'
                           '下次同类差评进来能直接查到是否已覆盖。',
        }),
        ('追溯', {'fields': ('user_id', 'conversation_link')}),
    )

    # ── 权限：反馈是用户产生的，不在后台新建 ───────────────────
    def has_add_permission(self, request):
        return False

    # ── 列表页 KPI ─────────────────────────────────────────────
    def changelist_view(self, request, extra_context=None):
        extra = dict(extra_context or {})
        base = reverse('admin:agent_messagefeedback_changelist')
        week_ago = timezone.now() - timedelta(days=7)
        total = MessageFeedback.objects.count()
        down = MessageFeedback.objects.filter(rating=MessageFeedback.Rating.DOWN)
        down_n = down.count()
        pending = down.filter(handled=False).count()
        week_down = down.filter(created_at__gte=week_ago).count()
        # 好评率只在有人评价时才有意义，0 条时显示「—」而不是 0%（否则像全是差评）
        rate = f'{(total - down_n) / total * 100:.0f}%' if total else '—'
        extra['feedback_kpi'] = [
            {'label': '待优化', 'value': pending,
             'url': base + '?rating=-1&handled=0', 'tone': 'warn'},
            {'label': '差评总数', 'value': down_n,
             'url': base + '?rating=-1', 'tone': 'bad'},
            {'label': '近 7 天差评', 'value': week_down,
             'url': base + '?rating=-1&created_at__gte=' + week_ago.strftime('%Y-%m-%d'),
             'tone': 'mute'},
            {'label': '好评率', 'value': rate, 'url': base, 'tone': 'ok'},
            {'label': '累计评价', 'value': total, 'url': base, 'tone': 'mute'},
        ]
        return super().changelist_view(request, extra)

    # ── 列表列 ─────────────────────────────────────────────────
    @admin.display(description='评价', ordering='rating')
    def rating_badge(self, obj):
        if obj.rating == MessageFeedback.Rating.UP:
            return format_html('<span class="zy-badge zy-badge-ok">👍 有用</span>')
        return format_html('<span class="zy-badge zy-badge-bad">👎 没用</span>')

    @admin.display(description='原因')
    def reason_display(self, obj):
        if obj.reason:
            return obj.reason
        return format_html('<span class="zy-trace-note">未选</span>')

    @admin.display(description='用户问的')
    def question_preview(self, obj):
        text = (obj.question or '').replace('\n', ' ').strip()
        if not text:
            return '—'
        return (text[:34] + '…') if len(text) > 34 else text

    @admin.display(description='检索情况')
    def recall_state(self, obj):
        """一看就知道这条差评是「知识库缺」还是「检索到了但答歪」。"""
        sources = obj.sources if isinstance(obj.sources, list) else []
        if not sources:
            return format_html(
                '<span class="zy-badge zy-badge-warn" title="这次回答没有引用任何知识库条目">'
                '✗ 未命中</span>')
        titles = '、'.join(
            str(s.get('title')) for s in sources[:5]
            if isinstance(s, dict) and s.get('title')
        )
        return format_html(
            '<span class="zy-badge zy-badge-ok" title="{}">✓ 命中 {} 条</span>',
            titles or '（无标题）', len(sources),
        )

    @admin.display(description='已处理', ordering='handled')
    def handled_badge(self, obj):
        if obj.handled:
            return format_html('<span class="zy-badge zy-badge-ok">已处理</span>')
        return format_html('<span class="zy-badge zy-badge-warn">待优化</span>')

    @admin.display(description='下一步')
    def kb_link(self, obj):
        """差评 → 新建知识库条目，标题预填用户原问。

        为什么标题用用户原问而不是"退货政策"这类规范名：
        用户提问的措辞本身就是检索时的 query，用原话当标题能让下一次
        同样问法的人直接命中；规范名可以之后再改。
        为什么不预填 content：**必须由人写标准答案**。把 AI 那句答歪的话
        复制进知识库，等于把错误固化下来，下次会答得更自信。
        """
        if obj.rating != MessageFeedback.Rating.DOWN:
            return format_html('<span class="zy-trace-note">—</span>')
        question = (obj.question or '').strip()
        if not question:
            return format_html('<span class="zy-trace-note">无提问，无法预填</span>')
        params = urlencode({'title': question[:100]})
        url = reverse('admin:agent_knowledgechunk_add') + '?' + params
        return format_html(
            '<a class="zy-op-btn zy-op-go" href="{}" title="标题已用用户原问预填，正文请写标准答案">'
            '➕ 补进知识库</a>', url)

    # ── 详情面板 ───────────────────────────────────────────────
    @admin.display(description='评价')
    def rating_display(self, obj):
        if not obj or not obj.pk:
            return '—'
        return self.rating_badge(obj)

    @admin.display(description='一问一答')
    def qa_panel(self, obj):
        if not obj or not obj.pk:
            return '—'
        question = obj.question or '（未记录到提问）'
        answer = obj.answer or '（未记录到回答）'
        parts = [
            format_html('<p class="zy-fb-q">用户问：{}</p>', question),
            format_html('<div class="zy-fb-a">{}</div>', answer),
        ]
        if obj.reason or obj.comment:
            hint = obj.reason or ''
            if obj.comment:
                hint = f'{hint}｜{obj.comment}' if hint else obj.comment
            parts.append(format_html('<p class="zy-trace-note">用户补充：{}</p>', hint))
        return format_html('<div class="zy-fb-qa">{}</div>', mark_safe(''.join(parts)))

    @admin.display(description='引用来源')
    def sources_panel(self, obj):
        if not obj or not obj.pk:
            return '—'
        sources = obj.sources if isinstance(obj.sources, list) else []
        if not sources:
            return format_html(
                '<p class="zy-trace-note">这次回答没有引用任何知识库条目 —— '
                '说明知识库里大概率确实缺这一类问题，直接补条目即可。</p>')
        rows = ''.join(
            format_html(
                '<li><b>{}</b> <span class="zy-trace-note">相关度 {}</span></li>',
                s.get('title') or '—', s.get('score'),
            )
            for s in sources if isinstance(s, dict)
        )
        return format_html(
            '<ul class="zy-trace-sources">{}</ul>'
            '<p class="zy-trace-note">条目在库里却没答对 → 优先查这条的正文是否'
            '漏了用户问的那个点，而不是急着新增。</p>',
            mark_safe(rows))

    @admin.display(description='完整会话')
    def conversation_link(self, obj):
        if not obj or not obj.pk or not obj.session_id:
            return '—'
        url = reverse('admin:agent_conversations_changelist') + f'?q={obj.session_id}'
        return format_html(
            '<a href="{}">在对话记录里看这个会话的全部消息 →</a>', url)


# ══════════════════════════════════════════════════════════════
# 转人工工单 —— 「AI 解决不了」之后的那一环
# ══════════════════════════════════════════════════════════════
# 这一页的核心不是「待办清单」，而是**上下文交接**：
# 坐席打开就能看到顾客说过什么、AI 查过哪些商品/订单、知识库命中了没有。
# 少了这些，转人工就退化成「让顾客重新描述一遍」，那是最差的体验。
@admin.action(description='🙋 分配给我')
def claim_tickets(modeladmin, request, queryset):
    n = 0
    for ticket in queryset:
        ticket.apply_transition(assignee=request.user,
                                status=(SupportTicket.Status.ASSIGNED
                                        if ticket.status == SupportTicket.Status.OPEN else None))
        n += 1
    modeladmin.message_user(request, f'已认领 {n} 张工单。')


@admin.action(description='💬 标记为已回复')
def mark_tickets_replied(modeladmin, request, queryset):
    n = 0
    for ticket in queryset:
        ticket.apply_transition(status=SupportTicket.Status.REPLIED)
        n += 1
    modeladmin.message_user(request, f'已把 {n} 张工单标记为已回复。')


@admin.action(description='✅ 标记为已解决')
def resolve_tickets(modeladmin, request, queryset):
    n = 0
    for ticket in queryset:
        ticket.apply_transition(status=SupportTicket.Status.RESOLVED)
        n += 1
    modeladmin.message_user(request, f'已解决 {n} 张工单。')


@admin.action(description='🔒 关闭（无需处理）')
def close_tickets(modeladmin, request, queryset):
    n = 0
    for ticket in queryset:
        ticket.apply_transition(status=SupportTicket.Status.CLOSED)
        n += 1
    modeladmin.message_user(request, f'已关闭 {n} 张工单。')


class TicketStatusFilter(admin.SimpleListFilter):
    """「未完结」把待受理 + 已分配 + 已回复合成一组 —— 这是坐席每天真正要看的集合。"""
    title = '处理进度'
    parameter_name = 'progress'

    def lookups(self, request, modeladmin):
        return (
            ('pending', '未完结（待受理/已分配/已回复）'),
            ('open', '只看待受理'),
            ('overdue', '超时未接'),
            ('done', '已结束（已解决/已关闭）'),
        )

    def queryset(self, request, queryset):
        v = self.value()
        S = SupportTicket.Status
        if v == 'pending':
            return queryset.filter(status__in=[S.OPEN, S.ASSIGNED, S.REPLIED])
        if v == 'open':
            return queryset.filter(status=S.OPEN)
        if v == 'done':
            return queryset.filter(status__in=[S.RESOLVED, S.CLOSED])
        if v == 'overdue':
            # 超时判定与模型里的 is_overdue 同一口径：还没首响且已过 SLA。
            # 用 SQL 表达是为了能在列表里筛，而不是取出来再在 Python 里过滤。
            q = Q(first_reply_at__isnull=True,
                  status__in=[S.OPEN, S.ASSIGNED])
            overdue_ids = [
                t.id for t in queryset.filter(q)
                if t.waiting_minutes > t.sla_minutes
            ]
            return queryset.filter(id__in=overdue_ids)
        return queryset


@admin.register(SupportTicket)
class SupportTicketAdmin(ZYModelAdmin):
    list_before_template = 'admin/ticket_list_banner.html'

    list_display = ('ticket_no', 'status_badge', 'priority_badge', 'reason_display',
                    'question_preview', 'waiting_display', 'assignee_display',
                    'snapshot_summary', 'row_ops')
    list_filter = (TicketStatusFilter, 'priority', 'reason', 'source', 'assignee', 'created_at')
    search_fields = ('ticket_no', 'question', 'detail', 'contact_phone',
                     'contact_name', 'session_id')
    date_hierarchy = 'created_at'
    list_per_page = 25
    ordering = ('-created_at',)
    list_display_links = ('ticket_no',)
    actions = (claim_tickets, mark_tickets_replied, resolve_tickets, close_tickets)
    save_on_top = True

    readonly_fields = ('ticket_no', 'session_id', 'user_id', 'source', 'created_at',
                       'assigned_at', 'first_reply_at', 'resolved_at',
                       'conversation_link', 'transcript_panel', 'tool_panel',
                       'context_panel')

    fieldsets = (
        ('工单', {
            'fields': ('ticket_no', 'status', 'priority', 'reason', 'source'),
        }),
        ('顾客', {
            'fields': ('contact_name', 'contact_phone', 'user_id', 'session_id',
                       'conversation_link'),
            'description': '电话来自用户绑定的手机号；顾客只报过一次号就不必再问。',
        }),
        ('问题', {'fields': ('question', 'detail')}),
        ('对话快照（转出时的上下文）', {
            'fields': ('transcript_panel',),
            'description': '这是顾客与 AI 的原始对话，坐席据此接话 —— '
                           '不要让顾客重复描述已经说过的内容。',
        }),
        ('AI 这轮做了什么', {
            'fields': ('context_panel', 'tool_panel'),
            'description': '工具调用与知识库命中一起看，能判断「是查了没有」还是「查到了没用上」。',
        }),
        ('处理', {
            'fields': ('assignee', 'resolution', 'assigned_at',
                       'first_reply_at', 'resolved_at'),
            'description': '改状态/受理人时，三个时间戳由系统自动维护'
                           '（首响时长 = first_reply_at − created_at）。',
        }),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('assignee')

    # ── 行内「认领」────────────────────────────────────────────
    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path('claim/', self.admin_site.admin_view(self.claim_view),
                 name='agent_supportticket_claim'),
        ]
        return custom + urls

    def claim_view(self, request):
        """行内一键认领：勾选→底部动作要 3 步，这个只要 1 步。"""
        if request.method != 'POST':
            return JsonResponse({'success': False, 'message': '仅支持 POST'}, status=405)
        pk, err = _post_json_id(request)
        if err is not None:
            return err
        ticket = SupportTicket.objects.filter(pk=pk).first()
        if ticket is None:
            return JsonResponse({'success': False, 'message': '工单不存在'}, status=404)
        if ticket.assignee_id and ticket.assignee_id != request.user.id:
            return JsonResponse(
                {'success': False,
                 'message': f'该工单已由 {ticket.assignee} 认领'}, status=409)
        ticket.apply_transition(
            assignee=request.user,
            status=(SupportTicket.Status.ASSIGNED
                    if ticket.status == SupportTicket.Status.OPEN else None))
        return JsonResponse({'success': True, 'value': True,
                             'message': f'已认领 {ticket.ticket_no}。'})

    # ── 列表页 KPI ─────────────────────────────────────────────
    def changelist_view(self, request, extra_context=None):
        extra = dict(extra_context or {})
        S = SupportTicket.Status
        base = reverse('admin:agent_supportticket_changelist')
        pending_qs = SupportTicket.objects.filter(status__in=[S.OPEN, S.ASSIGNED, S.REPLIED])
        pending = pending_qs.count()
        open_n = SupportTicket.objects.filter(status=S.OPEN).count()
        # 超时口径与 is_overdue 一致：未首响 + 过 SLA
        overdue = sum(1 for t in pending_qs.filter(first_reply_at__isnull=True)
                      if t.waiting_minutes > t.sla_minutes)
        mine = pending_qs.filter(assignee=request.user).count()
        today = SupportTicket.objects.filter(
            created_at__gte=timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        ).count()
        # 平均首响：只统计「已响过」的，没响的算 0 会美化数据
        replied = SupportTicket.objects.filter(first_reply_at__isnull=False)
        gaps = [t.first_response_minutes for t in replied[:500]
                if t.first_response_minutes is not None]
        avg_first = f'{sum(gaps) // len(gaps)} 分' if gaps else '—'
        extra['ticket_kpi'] = [
            {'label': '待受理', 'value': open_n, 'tone': 'warn',
             'url': base + '?progress=open'},
            {'label': '未完结', 'value': pending, 'tone': 'mute',
             'url': base + '?progress=pending'},
            {'label': '超时未接', 'value': overdue, 'tone': 'bad',
             'url': base + '?progress=overdue'},
            {'label': '我的待办', 'value': mine, 'tone': 'ok',
             'url': base + f'?progress=pending&assignee={request.user.id}'},
            {'label': '今日新增', 'value': today, 'tone': 'mute', 'url': base},
            {'label': '平均首响', 'value': avg_first, 'tone': 'mute', 'url': base},
        ]
        return super().changelist_view(request, extra)

    # ── 列表列 ─────────────────────────────────────────────────
    @admin.display(description='工单号', ordering='ticket_no')
    def ticket_no(self, obj):
        return obj.ticket_no or f'#{obj.pk}'

    @admin.display(description='状态', ordering='status')
    def status_badge(self, obj):
        # 状态色沿用后台约定：湖青=进行中 / 暖褐=待处理 / 中性=终态
        cls = {
            SupportTicket.Status.OPEN: 'zy-badge zy-badge-warn',
            SupportTicket.Status.ASSIGNED: 'zy-badge zy-badge-ok',
            SupportTicket.Status.REPLIED: 'zy-badge zy-badge-ok',
            SupportTicket.Status.RESOLVED: 'zy-badge zy-badge-mute',
            SupportTicket.Status.CLOSED: 'zy-badge zy-badge-mute',
        }.get(obj.status, 'zy-badge zy-badge-warn')
        return format_html('<span class="{}">{}</span>', cls, obj.get_status_display())

    @admin.display(description='优先级', ordering='priority')
    def priority_badge(self, obj):
        cls = {
            SupportTicket.Priority.URGENT: 'zy-badge zy-badge-bad',
            SupportTicket.Priority.HIGH: 'zy-badge zy-badge-warn',
        }.get(obj.priority, 'zy-badge zy-badge-mute')
        return format_html('<span class="{}">{}</span>', cls, obj.get_priority_display())

    @admin.display(description='原因', ordering='reason')
    def reason_display(self, obj):
        return obj.get_reason_display()

    @admin.display(description='顾客问的')
    def question_preview(self, obj):
        text = (obj.question or '').replace('\n', ' ').strip()
        if not text:
            return '—'
        return (text[:26] + '…') if len(text) > 26 else text

    @admin.display(description='已等待')
    def waiting_display(self, obj):
        minutes = obj.waiting_minutes
        text = f'{minutes} 分' if minutes < 60 else f'{minutes // 60} 时 {minutes % 60} 分'
        if obj.is_overdue:
            return format_html(
                '<span class="zy-badge zy-badge-bad" title="超过 SLA {} 分钟仍无人回复">'
                '⏰ {}</span>', obj.sla_minutes, text)
        return text

    @admin.display(description='受理人')
    def assignee_display(self, obj):
        if obj.assignee_id:
            return str(obj.assignee)
        return format_html('<span class="zy-trace-note">未分配</span>')

    @admin.display(description='随单上下文')
    def snapshot_summary(self, obj):
        """一眼看出这张单交接得全不全。"""
        parts = [f'对话 {obj.transcript_count}']
        orders = obj.related_orders if isinstance(obj.related_orders, list) else []
        products = obj.related_products if isinstance(obj.related_products, list) else []
        sources = obj.sources if isinstance(obj.sources, list) else []
        if products:
            parts.append(f'商品 {len(products)}')
        if orders:
            parts.append(f'订单 {len(orders)}')
        if sources:
            parts.append(f'知识 {len(sources)}')
        if not sources and not orders:
            # 这条最值得注意：AI 什么也没查到就转人工 = 大概率是知识盲区
            return format_html(
                '<span title="AI 没查到任何知识/订单就转人工，多半是知识库盲区">'
                '<span class="zy-badge zy-badge-warn">无据可查</span> {}</span>',
                ' · '.join(parts))
        return ' · '.join(parts)

    @admin.display(description='操作')
    def row_ops(self, obj):
        if obj.assignee_id:
            return format_html('<span class="zy-trace-note">—</span>')
        return format_html(
            '<button type="button" class="zy-op-btn zy-op-go"'
            ' data-zy-post="1" data-zy-url="{}" data-zy-id="{}">🙋 认领</button>',
            reverse('admin:agent_supportticket_claim'), obj.pk)

    # ── 详情面板 ───────────────────────────────────────────────
    @admin.display(description='完整会话')
    def conversation_link(self, obj):
        if not obj or not obj.pk or not obj.session_id:
            return '—'
        url = reverse('admin:agent_conversations_changelist') + f'?q={obj.session_id}'
        return format_html(
            '<a href="{}">在对话记录里看这个会话的全部消息 →</a>', url)

    @admin.display(description='对话快照')
    def transcript_panel(self, obj):
        if not obj or not obj.pk:
            return '—'
        rows = obj.transcript if isinstance(obj.transcript, list) else []
        if not rows:
            return format_html(
                '<p class="zy-trace-note">没有对话快照（可能是后台手工建单，'
                '或该会话消息已被清理）。</p>')
        html_rows = []
        for m in rows:
            if not isinstance(m, dict):
                continue
            is_user = m.get('role') == 'user'
            # 先转义再换行：直接把带 <br> 的字符串当参数传给 format_html 会被
            # conditional_escape 转成 &lt;br&gt;，页面上出现的是字面量而不是换行
            body = mark_safe(escape(m.get('content') or '').replace('\n', '<br>'))
            html_rows.append(format_html(
                '<div class="zy-tk-msg zy-tk-{}">'
                '<span class="zy-tk-who">{}</span>'
                '<div class="zy-tk-text">{}</div>'
                '<span class="zy-tk-at">{}</span>'
                '</div>',
                'user' if is_user else 'ai',
                '顾客' if is_user else 'AI',
                body,
                m.get('at') or '',
            ))
        return format_html(
            '<div class="zy-tk-thread">{}</div>',
            mark_safe(''.join(str(r) for r in html_rows)))

    @admin.display(description='知识库与关联')
    def context_panel(self, obj):
        if not obj or not obj.pk:
            return '—'
        sources = obj.sources if isinstance(obj.sources, list) else []
        orders = obj.related_orders if isinstance(obj.related_orders, list) else []
        products = obj.related_products if isinstance(obj.related_products, list) else []

        blocks = []
        if sources:
            items = ''.join(
                format_html('<li><b>{}</b> <span class="zy-trace-note">相关度 {}</span></li>',
                            s.get('title') or '—', s.get('score'))
                for s in sources if isinstance(s, dict)
            )
            blocks.append(format_html(
                '<p class="zy-tk-label">知识库命中（AI 引用了这些回答）</p>'
                '<ul class="zy-trace-sources">{}</ul>', mark_safe(items)))
        else:
            blocks.append(mark_safe(
                '<p class="zy-tk-label">知识库命中</p>'
                '<p class="zy-trace-note">一条都没命中 —— 这类问题大概率应该补进知识库，'
                '补完可在「检索测试」里验证能召回。</p>'))
        if products:
            blocks.append(format_html(
                '<p class="zy-tk-label">涉及商品</p><p class="zy-tk-chips">{}</p>',
                mark_safe(''.join(format_html('<span class="zy-tk-chip">{}</span>', p)
                                  for p in products[:10]))))
        if orders:
            blocks.append(format_html(
                '<p class="zy-tk-label">涉及订单</p><p class="zy-tk-chips">{}</p>',
                mark_safe(''.join(format_html('<span class="zy-tk-chip">{}</span>', o)
                                  for o in orders[:10]))))
        return format_html('<div class="zy-tk-ctx">{}</div>',
                           mark_safe(''.join(str(b) for b in blocks)))

    @admin.display(description='工具调用')
    def tool_panel(self, obj):
        if not obj or not obj.pk:
            return '—'
        calls = obj.tool_trace if isinstance(obj.tool_trace, list) else []
        if not calls:
            return format_html(
                '<p class="zy-trace-note">本轮没有调用工具就转人工了 —— '
                '说明是 AI 直接判断办不了（如投诉、情绪不满）。</p>')
        rows = ''.join(
            format_html('<li><b>{}</b> <span class="zy-trace-note">{}</span></li>',
                        c.get('name') or '—',
                        ', '.join(f'{k}={v}' for k, v in (c.get('args') or {}).items()) or '无参数')
            for c in calls if isinstance(c, dict)
        )
        return format_html('<ul class="zy-trace-sources">{}</ul>', mark_safe(rows))

    # ── 保存时维护时间戳（与动作按钮同一入口）─────────────────
    def save_model(self, request, obj, form, change):
        # 表单保存后 obj 已是新值，自己判断不出「旧状态」，所以先捞一次
        prev_status = None
        if change and 'status' in form.changed_data:
            prev_status = (SupportTicket.objects.filter(pk=obj.pk)
                           .values_list('status', flat=True).first())
        super().save_model(request, obj, form, change)
        if change:
            # 走 apply_transition 而不是在这里另写判断：与批量动作/行内认领
            # 完全同一口径，首响时长与解决时间不会因为「从哪改的」而不同
            obj.apply_transition(prev_status=prev_status)


# ══════════════════════════════════════════════════════════════
# 用户留言 — 已读管理
# ══════════════════════════════════════════════════════════════
@admin.register(ContactMessage)
class ContactMessageAdmin(ZYQuickToggleAdmin):
    list_display = ('id', 'name', 'phone', 'short_message', 'read_status',
                    'replied_status', 'quick_ops', 'created_at')
    search_fields = ('name', 'phone')
    list_filter = ('is_read',)
    list_per_page = 25
    ordering = ('id',)                                       # id 升序
    actions = [mark_as_read]

    # 任务书六·5：留言详情页留出「客服答复」区，答复时间由 save_model 自动打戳，
    # 避免人工填错；提交时间与答复时间都设为只读，保证审计痕迹不可篡改。
    fieldsets = (
        ('留言内容', {'fields': ('name', 'phone', 'email', 'message', 'created_at')}),
        ('客服处理', {'fields': ('is_read', 'reply', 'replied_at')}),
    )
    readonly_fields = ('created_at', 'replied_at')

    # 行内「标记已读 / 未读」一键切换（替代勾选+运行动作）
    toggle_field = 'is_read'
    toggle_url_name = 'agent_contactmessage_quick_toggle'
    toggle_on_label = '标记已读'
    toggle_off_label = '标记未读'

    def save_model(self, request, obj, form, change):
        """答复内容有改动时自动记录答复时间（客服受理留痕）。"""
        if 'reply' in getattr(form, 'changed_data', []):
            obj.replied_at = timezone.now()
        super().save_model(request, obj, form, change)

    @admin.display(description='内容预览')
    def short_message(self, obj):
        return (obj.message[:50] + '…') if obj.message and len(obj.message) > 50 else obj.message

    @admin.display(description='已读', boolean=True)
    def read_status(self, obj):
        return obj.is_read

    @admin.display(description='已答复', boolean=True)
    def replied_status(self, obj):
        return bool((obj.reply or '').strip())


# ══════════════════════════════════════════════════════════════
# 定制需求 — 已读管理
# ══════════════════════════════════════════════════════════════
@admin.register(CustomRequest)
class CustomRequestAdmin(ZYQuickToggleAdmin):
    list_display = ('id', 'name', 'phone', 'company', 'quantity', 'read_status',
                    'quick_ops', 'created_at')
    search_fields = ('name', 'phone', 'company')
    list_filter = ('is_read',)
    list_per_page = 25
    ordering = ('id',)                                       # id 升序
    actions = [mark_as_read]

    # 行内「标记已读 / 未读」一键切换
    toggle_field = 'is_read'
    toggle_url_name = 'agent_customrequest_quick_toggle'
    toggle_on_label = '标记已读'
    toggle_off_label = '标记未读'

    @admin.display(description='已读', boolean=True)
    def read_status(self, obj):
        return obj.is_read


# ══════════════════════════════════════════════════════════════
# 知识库管理（P2：RAG 知识库数据化，后台在线维护语料）
# ══════════════════════════════════════════════════════════════
@admin.register(KnowledgeChunk)
class KnowledgeChunkAdmin(ZYModelAdmin):
    list_display = ('id', 'title', 'category', 'is_active', 'updated_at', 'created_at')
    search_fields = ('title', 'keywords', 'content')
    list_filter = ('category', 'is_active')
    list_per_page = 25
    ordering = ('-updated_at',)

    # 知识库热更新（P1-7）：保存/删除后立即使内存 RAG 索引缓存失效，
    # 下次请求自动从 DB 重建索引，无需重启 Django 进程。
    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        invalidate_rag_cache()

    def delete_model(self, request, obj):
        super().delete_model(request, obj)
        invalidate_rag_cache()

    # 编辑时提示：keywords 用逗号分隔；保存后索引自动重建（无需重启）
    fieldsets = (
        (None, {'fields': ('title', 'category', 'keywords', 'content', 'is_active')}),
        ('提示', {'fields': (), 'description':
            'keywords 多个词用英文逗号分隔（如：退换,退货,退款）。'
            '保存或删除后索引会自动重建（无需重启进程）；也可在服务器执行 '
            '`python manage.py rebuild_rag` 手动全量重建。<br>'
            '想知道一句话实际会召回哪几条 → 左侧菜单「检索测试」'}),
    )

    # ══════════════════════════════════════════════════════════
    # 检索测试台（对齐 FastGPT「知识库单点搜索测试」/ Dify「引用预览」）
    # ══════════════════════════════════════════════════════════
    # 为什么值得有：批量指标（eval_rag 的 hit@k / MRR）回答的是"整体好不好"，
    # 而调知识库时人真正想知道的是"我刚改的这条，到底排第几、输给谁"。
    # 这里把三路名次与分数直接摆出来，同一句话切后端就能肉眼对比。
    SEARCH_TEST_BACKENDS = (
        ('tfidf', 'TF-IDF 字面路（零依赖）'),
        ('embedding', '语义向量（BGE-M3 + Chroma）'),
        ('hybrid', '双路混合（RRF 融合）'),
    )
    # 默认阈值随后端自适应，与 search_knowledge 保持同一口径 ——
    # 测试台调出来的分数必须能直接对上线上行为，否则"测着好看、线上召回空"
    DEFAULT_MIN_SCORE = {'tfidf': 1.5, 'embedding': 0.2, 'hybrid': 0.0}

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path('search-test/', self.admin_site.admin_view(self.search_test_view),
                 name='agent_knowledgechunk_search_test'),
        ]
        return custom + urls

    def _run_search(self, backend: str, query: str, top_k: int, min_score: float) -> dict:
        """跑一次检索并整理成模板要的形状；任何异常都收进 panel 而不是 500。"""
        from django.utils import timezone as _tz

        from agent.knowledge_data import get_engine

        label = dict(self.SEARCH_TEST_BACKENDS).get(backend, backend)
        panel = {
            'backend': backend, 'label': label, 'items': [],
            'error': '', 'elapsed_ms': 0, 'hit_count': 0,
        }
        started = _tz.now()
        try:
            engine = get_engine(backend)
            detailed = engine.retrieve_detailed(query, top_k=top_k, min_score=min_score)
        except Exception as exc:  # noqa: BLE001 - 语义后端缺 key / 网络不可达都属正常情况
            panel['error'] = f'{type(exc).__name__}: {exc}'
            return panel

        for hit in detailed:
            chunk = hit.get('chunk')
            meta = getattr(chunk, 'meta', {}) or {}
            routes = hit.get('routes') or {}
            answer = (meta.get('answer') or getattr(chunk, 'text', '') or '').strip()
            panel['items'].append({
                'title': meta.get('title') or '（无标题）',
                'category': meta.get('category') or '',
                'score': round(float(hit.get('score') or 0), 4),
                'rank': routes.get('rank'),
                'lexical_rank': routes.get('lexical_rank'),
                'semantic_rank': routes.get('semantic_rank'),
                'cosine': routes.get('cosine'),
                'bm25': routes.get('bm25'),
                'rrf': routes.get('rrf'),
                'degraded': routes.get('degraded'),
                'snippet': answer.replace('\n', ' ')[:180],
            })
        panel['hit_count'] = len(panel['items'])
        panel['elapsed_ms'] = int((_tz.now() - started).total_seconds() * 1000)
        return panel

    def search_test_view(self, request):
        """知识库检索测试台：一句话 → 召回明细（含三路名次）。"""
        from agent.models import KnowledgeChunk as _KC

        valid_backends = [b for b, _ in self.SEARCH_TEST_BACKENDS]
        current = (os.getenv('RAG_BACKEND', 'tfidf') or 'tfidf').strip().lower()
        if current not in valid_backends:
            current = 'tfidf'

        query = (request.GET.get('q') or '').strip()
        backend = (request.GET.get('backend') or current).strip().lower()
        if backend not in valid_backends:
            backend = current
        compare = request.GET.get('compare') == '1'

        try:
            top_k = max(1, min(10, int(request.GET.get('top_k') or 5)))
        except (TypeError, ValueError):
            top_k = 5

        raw_min = (request.GET.get('min_score') or '').strip()
        if raw_min:
            try:
                min_score = max(0.0, float(raw_min))
            except ValueError:
                min_score = self.DEFAULT_MIN_SCORE.get(backend, 0.0)
        else:
            min_score = self.DEFAULT_MIN_SCORE.get(backend, 0.0)

        panels = []
        if query:
            targets = valid_backends if compare else [backend]
            for b in targets:
                # 对比模式下每个后端用自己的默认阈值（尺度不同，不能共用一个数）
                ms = min_score if (not compare and raw_min) else self.DEFAULT_MIN_SCORE.get(b, 0.0)
                panels.append(self._run_search(b, query, top_k, ms))

        context = {
            **self.admin_site.each_context(request),
            'title': '知识库检索测试',
            'opts': self.model._meta,
            'q': query,
            'backend': backend,
            'compare': compare,
            'top_k': top_k,
            'min_score_raw': raw_min,
            'min_score': min_score,
            'backends': self.SEARCH_TEST_BACKENDS,
            'panels': panels,
            'chunk_total': _KC.objects.filter(is_active=True).count(),
            'env_backend': current,
        }
        return TemplateResponse(request, 'admin/knowledge_search_test.html', context)


# ══════════════════════════════════════════════════════════════
# 钱包 / 流水（让"钱从哪里来到哪里去"在后台可追溯）
# ══════════════════════════════════════════════════════════════
@admin.register(Wallet)
class WalletAdmin(ZYModelAdmin):
    """公司钱包「总览与调账」页（单例）。

    设计要点：**余额不可直接编辑**。钱包只保存一个"当前余额"结果值，任何一分钱的
    增减都必须先落成一条流水（右下角充值/扣款按钮，或订单发货/退货自动记账），
    这样"钱从哪来、到哪去"永远可追溯，也不会出现改数字不留痕的糊涂账。
    """
    list_display = ('id', 'balance_display', 'income_today_display', 'income_month_display',
                    'income_total_display', 'expense_total_display', 'updated_at')
    fieldsets = (
        (None, {
            'fields': ('balance',),
            'description': '余额由流水自动累加得出，此处不可直接修改。'
                           '要增减金额请点右下角「＋ 充值 / － 扣款」，'
                           '系统会自动写一条流水并同步余额。',
        }),
        ('财务统计（今日 / 本月 / 分类汇总）', {'fields': ('stats_panel',)}),
        ('📈 近 30 日收入趋势', {'fields': ('income_trend_panel',)}),
        ('🕐 最近 10 笔流水', {'fields': ('recent_txs_panel',)}),
        ('信息', {'fields': ('updated_at',)}),
    )
    readonly_fields = ('balance', 'updated_at', 'stats_panel',
                       'income_trend_panel', 'recent_txs_panel')

    class Media:
        js = ('admin/wallet_actions.js',)   # 详情页「充值 / 扣款」按钮

    def changelist_view(self, request, extra_context=None):
        """单例模型不摆"一行列表"——直接进总览详情页。

        账本（每一笔钱款一行）在「公司钱包 · 收支账本」页，
        侧栏「公司钱包」即指向那里。
        """
        return HttpResponseRedirect(
            reverse('admin:agent_wallet_change', args=[Wallet.get_solo().pk])
        )

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path('adjust/', self.admin_site.admin_view(self.adjust_view),
                 name='agent_wallet_adjust'),
        ]
        return custom + urls

    def adjust_view(self, request):
        """手动充值/扣款（POST JSON：{direction: income|expense, amount, note}）。"""
        if request.method != 'POST':
            return JsonResponse({'success': False, 'message': '仅支持 POST'}, status=405)
        import json
        try:
            data = json.loads(request.body or '{}')
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'message': '请求体必须是 JSON'}, status=400)
        direction = data.get('direction', 'income')
        if direction not in ('income', 'expense'):
            return JsonResponse({'success': False, 'message': '方向必须是 income 或 expense'}, status=400)
        try:
            amount = Decimal(str(data.get('amount') or 0))
        except Exception:
            return JsonResponse({'success': False, 'message': '金额必须是数字'}, status=400)
        if amount <= 0:
            return JsonResponse({'success': False, 'message': '金额必须大于 0'}, status=400)
        note = (data.get('note') or '').strip()
        if not note:
            # 每一笔钱款都必须写清来源/去向，否则事后无法对账
            return JsonResponse(
                {'success': False, 'message': '请填写款项说明（这笔钱从哪来 / 花到哪去）'},
                status=400,
            )
        tx = manual_wallet_adjust(amount, direction=direction, note=note, operator=request.user)
        if tx is None:
            return JsonResponse({'success': False, 'message': '记账失败（金额无效）'}, status=400)
        label = '充值' if direction == 'income' else '扣款'
        wallet = Wallet.get_solo()
        return JsonResponse({
            'success': True,
            'message': f'已{label} ¥{amount:,.2f}，当前余额 ¥{wallet.balance:,.2f}',
            'balance': str(wallet.balance),
        })

    def has_add_permission(self, request):
        return not Wallet.objects.exists()  # 首次未创建时允许新建一条

    def get_queryset(self, request):
        return Wallet.objects.filter(pk=1)

    @admin.display(description='当前余额')
    def balance_display(self, obj):
        color = 'var(--zy-accent)' if obj.balance >= 0 else 'var(--zy-warn)'
        val = f"{obj.balance or 0:,.2f}"
        return format_html('<b style="color:{};font-size:15px;">¥{}</b>', color, val)

    @admin.display(description='累计收入')
    def income_total_display(self, obj):
        s = Transaction.objects.filter(wallet=obj, tx_type=TxType.INCOME).aggregate(t=Sum('amount'))['t'] or 0
        return format_html('<span style="color:var(--zy-accent);">¥{}</span>', f"{s:,.2f}")

    @admin.display(description='今日收入')
    def income_today_display(self, obj):
        from datetime import date
        s = Transaction.objects.filter(
            wallet=obj, tx_type=TxType.INCOME, created_at__date=date.today()
        ).aggregate(t=Sum('amount'))['t'] or 0
        return format_html('<span style="color:var(--zy-accent);font-weight:600;">+¥{}</span>', f"{s:,.2f}")

    @admin.display(description='本月收入')
    def income_month_display(self, obj):
        from datetime import date
        s = Transaction.objects.filter(
            wallet=obj, tx_type=TxType.INCOME,
            created_at__date__gte=date.today().replace(day=1),
        ).aggregate(t=Sum('amount'))['t'] or 0
        return format_html('<span style="color:var(--zy-accent);font-weight:600;">+¥{}</span>', f"{s:,.2f}")

    @admin.display(description='累计支出')
    def expense_total_display(self, obj):
        s = Transaction.objects.filter(wallet=obj, tx_type=TxType.EXPENSE).aggregate(t=Sum('amount'))['t'] or 0
        return format_html('<span style="color:var(--zy-warn);">¥{}</span>', f"{s:,.2f}")

    @admin.display(description='财务统计')
    def stats_panel(self, obj):
        from datetime import date, timedelta
        today = date.today()
        month_start = today.replace(day=1)
        _in = Transaction.objects.filter(wallet=obj, tx_type=TxType.INCOME)
        _out = Transaction.objects.filter(wallet=obj, tx_type=TxType.EXPENSE)
        day_in = _in.filter(created_at__date=today).aggregate(t=Sum('amount'))['t'] or 0
        yesterday_in = _in.filter(
            created_at__date=today - timedelta(days=1)
        ).aggregate(t=Sum('amount'))['t'] or 0
        month_in = _in.filter(created_at__date__gte=month_start).aggregate(t=Sum('amount'))['t'] or 0
        month_out = _out.filter(created_at__date__gte=month_start).aggregate(t=Sum('amount'))['t'] or 0
        # 分类汇总
        cat_rows_html = ''
        for cat_value, cat_label in TxCategory.choices:
            for tx_type in (TxType.INCOME, TxType.EXPENSE):
                s = Transaction.objects.filter(
                    wallet=obj, tx_type=tx_type, category=cat_value
                ).aggregate(t=Sum('amount'))['t'] or 0
                if s > 0:
                    color = 'var(--zy-accent)' if tx_type == TxType.INCOME else 'var(--zy-warn)'
                    sign = '+' if tx_type == TxType.INCOME else '-'
                    type_label = '收入' if tx_type == TxType.INCOME else '支出'
                    cat_rows_html += (
                        f'<tr><td style="padding:6px 10px;">{cat_label}</td>'
                        f'<td style="padding:6px 10px;color:{color};">{type_label}</td>'
                        f'<td style="padding:6px 10px;text-align:right;color:{color};font-weight:600;">{sign}¥{s:,.2f}</td></tr>'
                    )
        if not cat_rows_html:
            cat_rows_html = '<tr><td colspan="3" style="padding:8px;color:var(--zy-text-mute);text-align:center;">暂无流水</td></tr>'
        net = (month_in or 0) - (month_out or 0)
        net_color = 'var(--zy-accent)' if net >= 0 else 'var(--zy-warn)'
        bal = float(obj.balance or 0)
        bal_color = 'var(--zy-accent)' if bal >= 0 else 'var(--zy-warn)'
        return format_html(
            '<div style="display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin:6px 0 18px;">'
            '<div style="background:var(--zy-surface);border:1px solid var(--zy-line);'
            'padding:12px 14px;border-radius:var(--zy-radius);">'
            '<div style="color:var(--zy-text-mute);font-size:12px;">当前余额</div>'
            '<div style="color:{bc};font-size:21px;font-weight:600;line-height:1.45;">¥{bal}</div></div>'
            '<div style="background:var(--zy-surface);border:1px solid var(--zy-line);'
            'padding:12px 14px;border-radius:var(--zy-radius);">'
            '<div style="color:var(--zy-text-mute);font-size:12px;">今日收入</div>'
            '<div style="color:var(--zy-accent);font-size:21px;font-weight:600;line-height:1.45;">+¥{ti}</div></div>'
            '<div style="background:var(--zy-surface);border:1px solid var(--zy-line);'
            'padding:12px 14px;border-radius:var(--zy-radius);">'
            '<div style="color:var(--zy-text-mute);font-size:12px;">昨日收入</div>'
            '<div style="color:var(--zy-accent);font-size:21px;font-weight:600;line-height:1.45;">+¥{yi}</div></div>'
            '<div style="background:var(--zy-surface);border:1px solid var(--zy-line);'
            'padding:12px 14px;border-radius:var(--zy-radius);">'
            '<div style="color:var(--zy-text-mute);font-size:12px;">本月收入</div>'
            '<div style="color:var(--zy-accent);font-size:21px;font-weight:600;line-height:1.45;">+¥{mi}</div></div>'
            '<div style="background:var(--zy-surface);border:1px solid var(--zy-line);'
            'padding:12px 14px;border-radius:var(--zy-radius);">'
            '<div style="color:var(--zy-text-mute);font-size:12px;">本月支出</div>'
            '<div style="color:var(--zy-warn);font-size:21px;font-weight:600;line-height:1.45;">-¥{mo}</div></div>'
            '<div style="background:var(--zy-surface);border:1px solid var(--zy-line);'
            'padding:12px 14px;border-radius:var(--zy-radius);">'
            '<div style="color:var(--zy-text-mute);font-size:12px;">本月净流</div>'
            '<div style="color:{nc};font-size:21px;font-weight:600;line-height:1.45;">¥{net}</div></div>'
            '</div>'
            '<div style="font-size:13px;font-weight:500;color:var(--zy-text);margin:8px 0 5px;">分类汇总</div>'
            '<table style="width:100%;border-collapse:collapse;font-size:13px;background:var(--zy-surface);border:1px solid var(--zy-line);border-radius:var(--zy-radius);overflow:hidden;">'
            '<thead><tr style="background:var(--zy-surface-2);color:var(--zy-text-soft);font-weight:500;">'
            '<th style="text-align:left;padding:8px 10px;font-weight:500;">分类</th>'
            '<th style="text-align:left;padding:8px 10px;font-weight:500;">类型</th>'
            '<th style="text-align:right;padding:8px 10px;font-weight:500;">累计金额</th>'
            '</tr></thead>'
            '<tbody>{cat_rows}</tbody>'
            '</table>',
            bc=bal_color, bal=f"{bal:,.2f}", ti=f"{day_in or 0:,.2f}", yi=f"{yesterday_in or 0:,.2f}",
            mi=f"{month_in or 0:,.2f}", mo=f"{month_out or 0:,.2f}",
            net=f"{net:,.2f}", nc=net_color, cat_rows=mark_safe(cat_rows_html),
        )

    @admin.display(description='近 30 日收入趋势')
    def income_trend_panel(self, obj):
        """近 30 日收入柱状趋势（纯 CSS，无需图表库）+ 全部流水入口。"""
        from datetime import date, timedelta

        from django.db.models.functions import TruncDate
        days = 30
        today = date.today()
        start = today - timedelta(days=days - 1)
        rows = list(
            Transaction.objects
            .filter(wallet=obj, tx_type=TxType.INCOME, created_at__date__gte=start)
            .annotate(d=TruncDate('created_at'))
            .values('d').annotate(s=Sum('amount'))
        )
        by_day = {r['d']: float(r['s'] or 0) for r in rows}
        series = [(start + timedelta(days=i), by_day.get(start + timedelta(days=i), 0.0)) for i in range(days)]
        max_v = max((v for _, v in series), default=0) or 1.0
        bars = ''.join(
            f'<div style="flex:1;display:flex;flex-direction:column;justify-content:flex-end;height:100%;" '
            f'title="{d.strftime("%m-%d")} 收入 +¥{v:,.2f}">'
            f'<div style="height:{max(v / max_v * 100, 1.5):.1f}%;border-radius:3px 3px 0 0;'
            f'background:{"linear-gradient(180deg,var(--zy-accent),var(--zy-accent))" if v > 0 else "var(--zy-line)"};"></div></div>'
            for d, v in series
        )
        total_30 = sum(v for _, v in series)
        link = reverse('admin:agent_transaction_changelist')
        return format_html(
            '<div style="margin:6px 0 18px;">'
            '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">'
            '<div style="font-size:12.5px;color:var(--zy-text-mute);">'
            '近 30 日收入合计 <b style="color:var(--zy-accent);font-size:15px;">+¥{total}</b>'
            ' · 单日峰值 <b style="color:var(--zy-accent);">¥{peak}</b></div>'
            '<a href="{link}" style="font-size:12.5px;color:var(--zy-accent);text-decoration:none;font-weight:600;">'
            '查看全部收支流水 →</a></div>'
            '<div style="display:flex;align-items:flex-end;gap:2px;height:110px;'
            'background:var(--zy-surface);border:1px solid var(--zy-line);border-radius:10px;padding:10px;">{bars}</div>'
            '<div style="display:flex;justify-content:space-between;font-size:10.5px;color:var(--zy-text-mute);margin-top:4px;">'
            '<span>{d0}</span><span>{dm}</span><span>{d1}</span></div></div>',
            total=f"{total_30:,.2f}", peak=f"{max_v:,.2f}", link=link,
            bars=mark_safe(bars), d0=start.strftime('%m-%d'),
            dm=(start + timedelta(days=days // 2)).strftime('%m-%d'), d1=today.strftime('%m-%d'),
        )

    @admin.display(description='最近 10 笔流水')
    def recent_txs_panel(self, obj):
        total_cnt = Transaction.objects.filter(wallet=obj).count()
        ledger_url = reverse('admin:agent_transaction_changelist')
        head = format_html(
            '<div style="display:flex;justify-content:space-between;align-items:center;margin:6px 0 8px;">'
            '<div style="font-size:12.5px;color:var(--zy-text-mute);">'
            '钱包共记录 <b style="color:var(--zy-accent);">{}</b> 笔钱款往来（下方为最近 10 笔）</div>'
            '<a href="{}" style="font-size:12.5px;color:var(--zy-accent);text-decoration:none;font-weight:600;">'
            '查看完整账本 →</a></div>',
            total_cnt, ledger_url,
        )
        txs = list(Transaction.objects.filter(wallet=obj).order_by('-created_at')[:10])
        if not txs:
            return format_html(
                '{}<p style="color:var(--zy-text-mute);padding:8px;">暂无流水（订单已发货/退货会自动写入）</p>', head
            )
        rows = []
        for t in txs:
            is_in = t.tx_type == TxType.INCOME
            sign = '+' if is_in else '-'
            color = 'var(--zy-accent)' if is_in else 'var(--zy-warn)'
            order_cell = '—'
            if t.order:
                order_cell = format_html(
                    '<a href="{}" style="color:var(--zy-accent);">{}</a>',
                    reverse('admin:agent_orders_change', args=[t.order.pk]),
                    t.order.order_no,
                )
            note = (t.note or '').replace('|', '｜')
            op_name = t.operator.username if t.operator else '—'
            rows.append(format_html(
                '<tr>'
                '<td style="padding:7px 10px;color:var(--zy-text-mute);white-space:nowrap;">{}</td>'
                '<td style="padding:7px 10px;white-space:nowrap;"><span style="color:{};font-weight:700;">{}¥{:,.2f}</span></td>'
                '<td style="padding:7px 10px;">{}</td>'
                '<td style="padding:7px 10px;color:var(--zy-text);">{}</td>'
                '<td style="padding:7px 10px;">{}</td>'
                '<td style="padding:7px 10px;color:var(--zy-text-mute);">{}</td>'
                '</tr>',
                t.created_at.strftime('%Y-%m-%d %H:%M'),
                color, sign, float(t.amount),
                t.category,
                note or '—',
                order_cell,
                op_name,
            ))
        return format_html(
            '{}'
            '<table style="width:100%;border-collapse:collapse;font-size:13px;background:var(--zy-surface);border:1px solid var(--zy-line);border-radius:8px;overflow:hidden;">'
            '<thead><tr style="background:var(--zy-surface-2);color:var(--zy-text);">'
            '<th style="text-align:left;padding:8px 10px;">时间</th>'
            '<th style="text-align:left;padding:8px 10px;">金额</th>'
            '<th style="text-align:left;padding:8px 10px;">分类</th>'
            '<th style="text-align:left;padding:8px 10px;">备注</th>'
            '<th style="text-align:left;padding:8px 10px;">关联订单</th>'
            '<th style="text-align:left;padding:8px 10px;">操作人</th>'
            '</tr></thead>'
            '<tbody>{}</tbody>'
            '</table>',
            head,
            mark_safe(''.join(str(r) for r in rows)),
        )


# ══════════════════════════════════════════════════════════════
# 用户资料（任务书二·5：客户类型 = 能不能看到批发价）
# ══════════════════════════════════════════════════════════════
@admin.register(UserProfile)
class UserProfileAdmin(ZYModelAdmin):
    """用户资料 —— 绑定手机号 / 收货人姓名 / **客户类型**。

    客户类型直接决定该账号看到与成交的价格（经销商才有批发价），改这里
    会立刻改变该账号在产品页、下单页、AI 报价里看到的价格。

    「身份来源」显示是用户自己切的还是后台核定的 —— 真实业务里经销商需要
    资质审核（营业执照），本项目为演示保留了用户自助切换，所以运营需要
    能一眼看出哪些身份是用户自己声明的。
    """
    list_display = ('user_link', 'nickname', 'phone', 'customer_type_badge',
                    'source_badge', 'updated_at')
    list_display_links = ('user_link',)
    list_filter = ('customer_type', 'customer_type_source')
    search_fields = ('user__username', 'user__email', 'phone', 'nickname')
    list_per_page = 30
    ordering = ('user_id',)
    readonly_fields = ('updated_at',)
    fieldsets = (
        ('账号', {'fields': ('user',)}),
        ('联系与收货', {
            'fields': ('phone', 'nickname'),
            'description': '手机号决定「我的订单」能看到哪些历史订单（未认领订单按手机号归属）。',
        }),
        ('客户类型（任务书二·5）', {
            'fields': ('customer_type', 'customer_type_source'),
            'description': ('经销商才可见批发价，且需达到起订量才按批发价成交；'
                            '个体钓友一律零售价。改这里会立刻影响该账号看到的价格。'),
        }),
        ('时间', {'fields': ('updated_at',)}),
    )

    @admin.display(description='用户', ordering='user_id')
    def user_link(self, obj):
        url = reverse('admin:auth_user_change', args=[obj.user_id])
        return format_html('<a href="{}">{}</a>', url, obj.user.username)

    @admin.display(description='客户类型', ordering='customer_type')
    def customer_type_badge(self, obj):
        wholesale = obj.customer_type == UserProfile.CustomerType.WHOLESALE
        bg, fg = ('var(--zy-ok-bg)', 'var(--zy-accent-strong)') if wholesale else ('var(--zy-surface-2)', 'var(--zy-text-soft)')
        return format_html(
            '<span style="background:{};color:{};padding:2px 9px;border-radius:6px;'
            'font-size:12px;font-weight:600">{}</span>',
            bg, fg, obj.get_customer_type_display(),
        )

    @admin.display(description='身份来源', ordering='customer_type_source')
    def source_badge(self, obj):
        source = obj.customer_type_source or ''
        if not source:
            return mark_safe('<span style="color:#bbb">— 默认</span>')
        label = UserProfile.TypeSource(source).label if source in UserProfile.TypeSource.values else source
        color = 'var(--zy-warn)' if source == UserProfile.TypeSource.SELF else 'var(--zy-text-mute)'
        return format_html('<span style="color:{}">{}</span>', color, label)


# ══════════════════════════════════════════════════════════════
# 商品评价（任务书六·4）
# ══════════════════════════════════════════════════════════════
@admin.register(Review)
class ReviewAdmin(ZYModelAdmin):
    """商品评价 —— 客户对「已完成」订单的打分与留言（每单一条）。

    设计立场：**评价是客户资产，后台只读**。
      · 不提供「新增」：评分只能由真实已完成订单产生，不接受人工补录；
      · 所有字段只读：均分一旦被人为改动，商品口碑数据就不可信了；
      · 保留删除：用于处理违规内容（删除后该订单可重新评价，这是有意的）。
    列表默认「最新在前」，方便观察新品/新批次的口碑变化。
    """
    list_display = ('id', 'created_at', 'product_link', 'stars_display',
                    'content_short', 'nickname_display', 'order_link')
    list_display_links = ('id', 'created_at')
    list_filter = ('rating', 'created_at')
    search_fields = ('content', 'order__order_no', 'order__customer_name', 'product_id')
    date_hierarchy = 'created_at'
    list_per_page = 30
    ordering = ('-created_at', '-id')
    readonly_fields = ('order', 'product_id', 'user', 'rating', 'content',
                       'created_at', 'updated_at')

    def has_add_permission(self, request):
        # 后台不人工造评价 —— 评分必须来自真实已完成订单
        return False

    @admin.display(description='商品', ordering='product_id')
    def product_link(self, obj):
        p = Products.objects.filter(id=obj.product_id).first()
        if p is None:
            # 商品被硬删或历史脏数据：仍显示 id，别让这一行看起来"没关联"
            return format_html('<span style="color:var(--zy-text-mute)">#{}</span>', obj.product_id)
        url = reverse('admin:agent_products_change', args=[p.pk])
        return format_html('<a href="{}">{} {}</a>', url, p.sku or '', p.name)

    @admin.display(description='评分', ordering='rating')
    def stars_display(self, obj):
        # 4–5 星暖色、3 星灰、1–2 星红色：一眼看出差评
        color = 'var(--zy-warn)' if obj.rating >= 4 else ('var(--zy-text-mute)' if obj.rating == 3 else 'var(--zy-danger)')
        return format_html(
            '<span style="color:{};letter-spacing:1px">{}</span>'
            '<span style="color:var(--zy-text-mute);margin-left:6px">{}</span>',
            color, obj.stars, obj.rating,
        )

    @admin.display(description='评价内容')
    def content_short(self, obj):
        text = (obj.content or '').strip()
        if not text:
            return mark_safe('<span style="color:#bbb">— 仅打分 —</span>')
        return text[:40] + ('…' if len(text) > 40 else '')

    @admin.display(description='评价人')
    def nickname_display(self, obj):
        # 后台看得见（客服需要回访），前台商品页由 reviews.mask_name 脱敏 —— 宽严分明
        name = (obj.order.customer_name if obj.order_id else '') or ''
        return name or '匿名客户'

    @admin.display(description='关联订单')
    def order_link(self, obj):
        if not obj.order_id:
            return '—'
        url = reverse('admin:agent_orders_change', args=[obj.order_id])
        return format_html('<a href="{}">{}</a>', url, obj.order.order_no)


@admin.register(Transaction)
class TransactionAdmin(ZYModelAdmin):
    """公司钱包 · 收支账本 —— **每一笔钱款一行**，可筛选、可搜索、可导出。

    之前「公司钱包」页只有一行余额汇总，看不到钱是怎么进来的；本页把每一笔往来
    都列出来（含该笔之后的账户余额），账目只读、不可改不可删，保证可追溯。
    """
    list_display = ('created_at', 'tx_type_badge', 'category', 'amount_display',
                    'balance_after_display', 'note', 'order_link', 'operator')
    list_display_links = ('created_at',)
    list_filter = ('tx_type', 'category', 'created_at')
    search_fields = ('order__order_no', 'note', 'amount')
    date_hierarchy = 'created_at'
    list_per_page = 30
    ordering = ('-created_at', '-id')
    list_before_template = 'admin/agent/transaction/list_before.html'
    readonly_fields = ('wallet', 'tx_type', 'category', 'amount', 'order', 'note', 'operator', 'created_at')
    actions = ('export_ledger_csv',)

    class Media:
        # 账本页右下角也提供「充值 / 扣款」入口（与钱包总览页同一套弹窗）
        js = ('admin/wallet_actions.js',)

    # ── 账本顶部：钱包概览 + 对账状态 + 导出/总览入口 ──────────────
    def changelist_view(self, request, extra_context=None):
        # /admin/agent/transaction/?export=csv → 导出「当前筛选结果」为 CSV
        if request.GET.get('export') == 'csv':
            # 注意：admin 的 ChangeList 会把不认识的 GET 参数当作模型字段查询，
            # 直接带着 export=csv 建 ChangeList 会抛 IncorrectLookupParameters。
            # 所以先临时摘掉该参数，拿到过滤后的 queryset 再导出。
            original_get = request.GET
            clean_get = original_get.copy()
            del clean_get['export']
            request.GET = clean_get
            try:
                cl = self.get_changelist_instance(request)
                queryset = cl.get_queryset(request)
            finally:
                request.GET = original_get
            return self._ledger_csv_response(queryset)

        extra = dict(extra_context or {})
        extra.setdefault('title', '公司钱包 · 收支账本')
        extra['wallet_panel'] = self.ledger_overview_panel()
        return super().changelist_view(request, extra)

    # ── 余额快照：流水 id → 该笔之后的余额（整本账正序累加） ────────
    _balance_local = threading.local()

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        # 预先算好整本账的累计余额（"余额"列用）。只按时间正序累加一次，
        # 因此**筛选/搜索都不会让余额列失真**（若用 SQL 窗口函数，WHERE 会先
        # 生效导致筛出来的行余额全错）。
        self._balance_local.map = self._build_balance_map()
        return qs

    @staticmethod
    def _build_balance_map():
        """{流水id: 该笔之后的钱包余额}，按 created_at, id 正序累加。"""
        bal = Decimal('0')
        out = {}
        rows = (Transaction.objects
                .order_by('created_at', 'id')
                .values_list('id', 'tx_type', 'amount')
                .iterator(chunk_size=2000))
        for tid, ttype, amt in rows:
            bal += (amt if ttype == TxType.INCOME else -amt)
            out[tid] = bal
        return out

    def _balance_map(self):
        mp = getattr(self._balance_local, 'map', None)
        if mp is None:
            mp = self._build_balance_map()
            self._balance_local.map = mp
        return mp

    @admin.display(description='余额')
    def balance_after_display(self, obj):
        bal = self._balance_map().get(obj.pk)
        if bal is None:
            return '—'
        color = 'var(--zy-accent)' if bal >= 0 else 'var(--zy-warn)'
        return format_html('<span style="color:{};font-weight:600;">¥{}</span>',
                           color, f"{bal:,.2f}")

    # ── 顶部概览面板 ──────────────────────────────────────────────
    def ledger_overview_panel(self):
        from datetime import date, timedelta
        wallet = Wallet.get_solo()
        agree = Transaction.objects.filter(wallet=wallet)
        agg = {}
        for ttype in (TxType.INCOME, TxType.EXPENSE):
            agg[ttype] = agree.filter(tx_type=ttype).aggregate(
                s=Sum('amount'), n=Count('id'))
        in_sum = agg[TxType.INCOME]['s'] or Decimal('0')
        out_sum = agg[TxType.EXPENSE]['s'] or Decimal('0')
        in_cnt = agg[TxType.INCOME]['n'] or 0
        out_cnt = agg[TxType.EXPENSE]['n'] or 0
        total_cnt = in_cnt + out_cnt
        led_sum = in_sum - out_sum
        balance = wallet.balance or Decimal('0')
        diff = balance - led_sum

        today = date.today()
        month_start = today.replace(day=1)
        day_in = (agree.filter(tx_type=TxType.INCOME, created_at__date=today)
                  .aggregate(s=Sum('amount'))['s'] or Decimal('0'))
        month_in = (agree.filter(tx_type=TxType.INCOME, created_at__date__gte=month_start)
                    .aggregate(s=Sum('amount'))['s'] or Decimal('0'))
        month_out = (agree.filter(tx_type=TxType.EXPENSE, created_at__date__gte=month_start)
                     .aggregate(s=Sum('amount'))['s'] or Decimal('0'))
        week_in = (agree.filter(tx_type=TxType.INCOME,
                                created_at__date__gte=today - timedelta(days=6))
                   .aggregate(s=Sum('amount'))['s'] or Decimal('0'))

        bal_color = 'var(--zy-accent)' if balance >= 0 else 'var(--zy-warn)'

        def card(label, value, color, bg, note=''):
            note_html = (f'<div style="color:var(--zy-text-mute);font-size:11px;margin-top:2px;">{note}</div>'
                         if note else '')
            return (
                f'<div style="background:{bg};padding:11px 14px;border-radius:10px;'
                f'border-left:4px solid {color};">'
                f'<div style="color:var(--zy-text-soft);font-size:12px;">{label}</div>'
                f'<div style="color:{color};font-size:20px;font-weight:700;line-height:1.45;">{value}</div>'
                f'{note_html}</div>'
            )

        cards = ''.join([
            card('当前余额', f'¥{balance:,.2f}', bal_color, 'var(--zy-canvas)',
                 f'{total_cnt} 笔往来'),
            card('今日收入', f'+¥{day_in:,.2f}', 'var(--zy-accent)', 'var(--zy-accent-soft)'),
            card('近 7 日收入', f'+¥{week_in:,.2f}', 'var(--zy-accent)', 'var(--zy-accent-soft)'),
            card('本月收入', f'+¥{month_in:,.2f}', 'var(--zy-accent)', 'var(--zy-accent-soft)'),
            card('本月支出', f'-¥{month_out:,.2f}', 'var(--zy-warn)', 'var(--zy-danger-bg)'),
            card('累计收入 / 支出', f'{in_sum:,.2f} / {out_sum:,.2f}', 'var(--zy-accent)', 'var(--zy-accent-soft)',
                 f'{in_cnt} 收 / {out_cnt} 支'),
        ])

        # 对账状态：流水累计 vs 钱包余额
        if abs(diff) < Decimal('0.005'):
            recon = ('<div style="background:var(--zy-accent-soft);border-left:4px solid var(--zy-accent);'
                     'padding:9px 12px;border-radius:8px;font-size:12.5px;color:var(--zy-accent-strong);">'
                     '✓ 账实相符：流水累计与钱包余额一致（'
                     f'¥{led_sum:,.2f}）。每一笔变动都有记录可查。</div>')
        else:
            recon = ('<div style="background:var(--zy-warn-bg);border-left:4px solid var(--zy-warn);'
                     'padding:9px 12px;border-radius:8px;font-size:12.5px;color:var(--zy-warn);">'
                     f'⚠ 账实不符：流水累计 ¥{led_sum:,.2f}，钱包余额 ¥{balance:,.2f}，'
                     f'差额 <b>¥{diff:,.2f}</b>。多为历史数据在"自动记账"上线前已发生变动所致，'
                     '可执行 <code>python manage.py backfill_wallet --apply --reconcile</code> 补平。</div>')

        export_url = reverse('admin:agent_transaction_changelist') + '?export=csv'
        overview_url = reverse('admin:agent_wallet_change', args=[wallet.pk])
        return format_html(
            '<div style="margin:4px 0 14px;">'
            '<div style="display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;">{cards}</div>'
            '<div style="margin-top:10px;display:flex;gap:10px;align-items:center;flex-wrap:wrap;">'
            '<div style="flex:1;min-width:280px;">{recon}</div>'
            '<a href="{overview}" style="font-size:12.5px;color:var(--zy-accent);text-decoration:none;font-weight:600;">'
            '钱包总览与调账 →</a>'
            '<a href="{export}" style="font-size:12.5px;color:var(--zy-accent);text-decoration:none;font-weight:600;">'
            '⬇ 导出当前筛选为 CSV</a>'
            '</div>'
            '<div style="margin-top:8px;font-size:11.5px;color:var(--zy-text-mute);">'
            '「余额」列为该笔钱款入账/出账之后的钱包余额，便于逐笔对账。'
            '账目为只读：不可改、不可删——要更正只能再记一笔反向流水。'
            '</div></div>',
            cards=mark_safe(cards), recon=mark_safe(recon),
            overview=overview_url, export=export_url,
        )

    # ── CSV 导出 ──────────────────────────────────────────────────
    @admin.action(description='⬇ 导出选中流水为 CSV')
    def export_ledger_csv(self, request, queryset):
        return self._ledger_csv_response(queryset)

    def _ledger_csv_response(self, queryset):
        from datetime import datetime
        resp = HttpResponse(content_type='text/csv; charset=utf-8-sig')
        stamp = datetime.now().strftime('%Y%m%d%H%M')
        resp['Content-Disposition'] = f'attachment; filename="wallet_ledger_{stamp}.csv"'
        resp.write('\ufeff')  # BOM：Excel 直接双击不乱码
        writer = csv.writer(resp)
        writer.writerow(['流水号', '时间', '类型', '分类', '金额', '余额',
                         '说明', '关联订单', '操作人'])
        bmap = self._build_balance_map()
        total_in = total_out = Decimal('0')
        for t in queryset.order_by('created_at', 'id'):
            is_in = t.tx_type == TxType.INCOME
            if is_in:
                total_in += t.amount
            else:
                total_out += t.amount
            writer.writerow([
                t.pk,
                # 本项目 USE_TZ=False，created_at 是朴素本地时间，不能再 localtime()
                t.created_at.strftime('%Y-%m-%d %H:%M:%S'),
                t.tx_type, t.category,
                f'{"+" if is_in else "-"}{t.amount:.2f}',
                f'{bmap.get(t.pk, Decimal("0")):.2f}',
                t.note, t.order.order_no if t.order else '',
                t.operator.username if t.operator else '',
            ])
        writer.writerow([])
        writer.writerow(['合计', '', f'收入 {total_in:.2f}', '', '', '',
                         f'支出 {total_out:.2f}', f'净额 {total_in - total_out:.2f}', ''])
        return resp

    def has_add_permission(self, request):
        return False  # 流水只能由系统/服务写入，避免人为乱账

    def has_delete_permission(self, request, obj=None):
        return False  # 账目不可删（删了就查不到钱去哪了）

    @admin.display(description='类型')
    def tx_type_badge(self, obj):
        if obj.tx_type == TxType.INCOME:
            return format_html('<span style="display:inline-block;padding:2px 10px;border-radius:6px;'
                               'background:var(--zy-ok-bg);color:var(--zy-accent-strong);font-weight:600;">收入</span>')
        return format_html('<span style="display:inline-block;padding:2px 10px;border-radius:6px;'
                           'background:var(--zy-danger-bg);color:var(--zy-warn);font-weight:600;">支出</span>')

    @admin.display(description='金额', ordering='amount')
    def amount_display(self, obj):
        sign = '+' if obj.tx_type == TxType.INCOME else '-'
        color = 'var(--zy-accent)' if obj.tx_type == TxType.INCOME else 'var(--zy-warn)'
        return format_html('<b style="color:{};">{}¥{}</b>', color, sign, f"{obj.amount:,.2f}")

    @admin.display(description='关联订单')
    def order_link(self, obj):
        if not obj.order:
            return '—'
        url = reverse('admin:agent_orders_change', args=[obj.order.pk])
        return format_html('<a href="{}">{}</a>', url, obj.order.order_no)


# ══════════════════════════════════════════════════════════════
# 用户侧钱包（C 端余额）—— **只读账本**
#
# 故意不给「新增 / 修改 / 删除」：余额唯一合法的改动途径是
# `agent/user_wallet.py` 的 充值 / 支付 / 退款，它们会在同一个事务里
# 既改 balance、又写一条流水。若放行后台直接改 balance，
# 流水与余额会立刻对不上，而且不留任何痕迹说明差额从哪来 ——
# 「账实不符」就是这么来的。想看余额是怎么变成今天这样的，看流水页即可。
#
# 配色沿用后台的状态语义（见 zy-tokens.css）：
#   充值 → 湖青（钱进来，正向）／支付 → 中性（只是把预存花掉，非异常）
#   退款 → 暖褐（逆向操作，值得留意）
# ══════════════════════════════════════════════════════════════
@admin.register(UserWallet)
class UserWalletAdmin(ZYModelAdmin):
    list_display = ('id', 'user_link', 'balance_display', 'tx_link', 'updated_at')
    search_fields = ('user__username', 'user__email', 'user__userprofile__phone')
    ordering = ('-balance', 'id')
    readonly_fields = ('user', 'balance', 'created_at', 'updated_at')
    list_select_related = ('user',)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description='账号')
    def user_link(self, obj):
        if not obj.user_id:
            return '—'
        url = reverse('admin:auth_user_change', args=[obj.user_id])
        profile = getattr(obj.user, 'userprofile', None)
        phone = getattr(profile, 'phone', '') or ''
        label = obj.user.username
        if phone:
            label += f'（{phone}）'
        return format_html('<a href="{}">{}</a>', url, label)

    @admin.display(description='余额', ordering='balance')
    def balance_display(self, obj):
        bal = obj.balance or Decimal('0')
        color = 'var(--zy-accent)' if bal > 0 else 'var(--zy-text-mute)'
        return format_html('<b style="color:{};">¥{:,.2f}</b>', color, bal)

    @admin.display(description='流水')
    def tx_link(self, obj):
        n = obj.transactions.count()
        if not n:
            return format_html('<span style="color:var(--zy-text-mute);">0 笔</span>')
        url = reverse('admin:agent_usertransaction_changelist') + f'?wallet__id__exact={obj.pk}'
        return format_html('<a href="{}">{} 笔 →</a>', url, n)


@admin.register(UserTransaction)
class UserTransactionAdmin(ZYModelAdmin):
    list_display = ('id', 'created_at', 'user_link', 'kind_badge',
                    'amount_display', 'balance_after', 'order_no', 'note')
    list_filter = ('kind',)
    search_fields = ('order_no', 'note', 'wallet__user__username',
                     'wallet__user__userprofile__phone')
    date_hierarchy = 'created_at'
    ordering = ('-created_at', '-id')
    list_select_related = ('wallet', 'wallet__user')
    readonly_fields = ('wallet', 'kind', 'amount', 'balance_after',
                       'order_no', 'note', 'created_at')

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description='账号')
    def user_link(self, obj):
        wallet = obj.wallet
        if not wallet or not wallet.user_id:
            return '—'
        url = reverse('admin:auth_user_change', args=[wallet.user_id])
        return format_html('<a href="{}">{}</a>', url, wallet.user.username)

    @admin.display(description='类型', ordering='kind')
    def kind_badge(self, obj):
        if obj.kind == UserTxKind.RECHARGE:
            bg, fg = 'var(--zy-ok-bg)', 'var(--zy-accent-strong)'
        elif obj.kind == UserTxKind.REFUND:
            bg, fg = 'var(--zy-warn-bg)', 'var(--zy-warn)'
        else:
            bg, fg = 'var(--zy-surface-2)', 'var(--zy-text-soft)'
        return format_html(
            '<span style="display:inline-block;padding:2px 10px;border-radius:6px;'
            'background:{};color:{};font-weight:600;">{}</span>', bg, fg, obj.kind,
        )

    @admin.display(description='金额', ordering='amount')
    def amount_display(self, obj):
        incoming = obj.kind in (UserTxKind.RECHARGE, UserTxKind.REFUND)
        sign = '+' if incoming else '-'
        color = 'var(--zy-warn)' if obj.kind == UserTxKind.REFUND else (
            'var(--zy-accent)' if incoming else 'var(--zy-text-soft)')
        return format_html('<b style="color:{};">{}¥{:,.2f}</b>', color, sign, obj.amount)


# ══════════════════════════════════════════════════════════════
# 自定义 User 管理（id 升序、补全删除等动作、Unfold 主题）
# ══════════════════════════════════════════════════════════════
@admin.action(description='🔒 停用选中用户')
def deactivate_users(modeladmin, request, queryset):
    n = queryset.update(is_active=False)
    modeladmin.message_user(request, f'已停用 {n} 个用户。')


@admin.action(description='✅ 启用选中用户')
def activate_users(modeladmin, request, queryset):
    n = queryset.update(is_active=True)
    modeladmin.message_user(request, f'已启用 {n} 个用户。')


User = get_user_model()
# 注销 Django 默认 UserAdmin，改用我们自己的
admin.site.unregister(User)
# 注销 Django 默认 GroupAdmin（它的 changelist 标题还是"选择 组 来修改"），换成继承 ZYModelAdmin 的版本
try:
    from django.contrib.auth.admin import GroupAdmin as DjangoGroupAdmin
    from django.contrib.auth.models import Group
    admin.site.unregister(Group)
    @admin.register(Group)
    class ZYGroupAdmin(ZYModelAdmin, DjangoGroupAdmin):
        list_display = ('name',)
        search_fields = ('name',)
        ordering = ('id',)
except Exception:
    pass

# 隐藏 token_blacklist（JWT 内部模块，业务后台不需要；模型仍可用，只是不在 admin 露出来）
try:
    from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
    admin.site.unregister(OutstandingToken)
    admin.site.unregister(BlacklistedToken)
except Exception:
    pass


@admin.register(User)
class ZYUserAdmin(ZYModelAdmin, DjangoUserAdmin):
    """中渔天下用户管理：id 升序、显式动作（含删除）、更紧凑的列表展示。"""
    list_display = ('id', 'username', 'email', 'is_active', 'is_staff', 'is_superuser', 'date_joined', 'last_login')
    list_filter = ('is_staff', 'is_superuser', 'is_active', 'groups')
    search_fields = ('username', 'email', 'first_name', 'last_name')
    ordering = ('id',)  # 关键：id 升序
    list_per_page = 25
    actions = ['delete_selected', deactivate_users, activate_users]

    # 详情页：用 DjangoUserAdmin 的 fieldsets（保持原样）
    fieldsets = DjangoUserAdmin.fieldsets
    add_fieldsets = DjangoUserAdmin.add_fieldsets
