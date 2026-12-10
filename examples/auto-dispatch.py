# -*- coding: utf-8 -*-
# 【作品集摘录】xiaDan 同城配送平台 · 脱敏展示片段（非完整源码）
# 派单引擎：按目的地区域落区、指定达人优先、接单数最少优先、无档案回落大厅；
# 三种配送流程（单目的地/一取一送/多目的地）生成地址点与配送单。
# 业务背景与联系方式见仓库根目录 README.md

"""服务单配送流程派单引擎。

支付到账后由 views_service._finish_service_pay 调用：
1. 按 flow_type 创建 DeliveryOrder + OrderPoint（复用配送底座，四轮小件不动）
2. 类型1：指定服务人员优先；否则按目的地落区，在片区在岗人员里按接单数最少派单
3. 无人/未落区：回落抢单大厅（assign_mode=HALL，不丢单）
4. 类型2/3：直接进抢单大厅，沿用现有骑手抢单

设计要点：
- 类型1 的 PICKUP 是虚拟起点（坐标=目的地，用户端不展示），骑手端按 flow_type
  跳过取货段，直接从当前位置导航到目的地。这样 OrderPoint/计价/路径规划零改动。
- 全程在调用方的事务内执行（_finish_service_pay 的 atomic），保证幂等。
"""

import math
import secrets
from decimal import Decimal

from django.db.models import Count, Q

from .business import generate_order_no
from .models import DeliveryOrder, OrderPoint, Zone
from .service_models import ServiceOrder, ServiceProvider


# 类型1的配送单 module_type：SEND（帮我送），骑手端展示统一用"服务配送"
FLOW_MODULE_MAP = {1: "SEND", 2: "SEND", 3: "SEND"}
FLOW_SERVICE_TYPE_MAP = {1: "", 2: "", 3: "FOUR_SMALL"}


def haversine_km(lat1, lng1, lat2, lng2) -> float:
    """两点球面距离(km)。"""
    R = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def nearest_zone(lat, lng):
    """目的地落区：算到各服务片区中心的距离，落在半径内即命中，多个取最近。"""
    if lat is None or lng is None:
        return None, None
    best, best_dist = None, None
    for z in Zone.objects.filter(is_service_area=True, status=1).exclude(
        center_lat__isnull=True
    ).exclude(center_lng__isnull=True):
        d = haversine_km(lat, lng, z.center_lat, z.center_lng)
        if d <= z.radius_km and (best_dist is None or d < best_dist):
            best, best_dist = z, d
    return best, best_dist


def pick_dispatch_provider(order):
    """类型1派单：指定优先；否则片区内在岗、接单数最少者。返回 (provider, mode)。

    在岗 = service_open + is_approved + 非 busy。
    指定服务人员若不可用（关闭/未审核/忙）则回落区域自动派。
    """
    if order.provider_id:
        p = ServiceProvider.objects.filter(
            pk=order.provider_id, service_open=True, is_approved=True, busy=False
        ).first()
        if p:
            return p, "DESIGNATED"

    if not order.dest_zone_id:
        return None, "HALL"

    candidates = (
        ServiceProvider.objects.filter(
            service_zone_id=order.dest_zone_id,
            service_open=True,
            is_approved=True,
            busy=False,
        )
        .annotate(active=Count("assigned_orders", filter=Q(assigned_orders__status__in=[1, 2, 3])))
        .order_by("active", "id")
    )
    p = candidates.first()
    return (p, "AUTO") if p else (None, "HALL")


def _make_points(order, dest_address, dest_name):
    """生成地址点数组。类型1 的 PICKUP 为虚拟起点，坐标=目的地。"""
    lat = order.dest_lat if order.dest_lat is not None else 0.0
    lng = order.dest_lng if order.dest_lng is not None else 0.0
    points = [
        {
            "type": "PICKUP",
            "name": "出发地",
            "address": "服务平台（虚拟起点）",
            "lat": lat,
            "lng": lng,
            "contact_name": order.contact_name,
            "contact_mobile": order.contact_mobile,
            # 类型1：虚拟起点预先标记完成，骑手端跳过取货段
            "pre_done": order.flow_type == 1,
            "no_code": order.flow_type == 1,
        },
        {
            "type": "DROPOFF",
            "name": dest_name or order.category_name,
            "address": dest_address,
            "lat": lat,
            "lng": lng,
            "contact_name": order.contact_name,
            "contact_mobile": order.contact_mobile,
            # 类型1：目的地免收货码，仅照片留证
            "no_code": order.flow_type == 1,
        },
    ]
    return points


def create_delivery_for_service(order):
    """按 flow_type 创建配送单 + 地址点，返回 DeliveryOrder。"""
    flow = order.flow_type or 1
    dest_address = order.addr1 or order.addr2 or ""
    dest_name = order.sub_name or order.category_name

    pts = _make_points(order, dest_address, dest_name)
    now = None  # 支付已到账，配送单直接置待接单/已派

    dorder = DeliveryOrder(
        order_no=generate_order_no(),
        customer=order.user,
        rider=None,
        module_type=FLOW_MODULE_MAP.get(flow, "SEND"),
        module_name="服务配送",
        start_name="出发地",
        end_name=pts[-1]["name"],
        start_mobile=order.contact_mobile,
        end_mobile=order.contact_mobile,
        service_type=FLOW_SERVICE_TYPE_MAP.get(flow, ""),
        province="",
        city="",
        distance_meters=0,
        weight_kg=5.0,
        remark=order.remark or "",
        required_vehicle_types=[],
        base_fee=Decimal(str(order.base_fee or 0)),
        total_amount=Decimal(str(order.total_amount or 0)),
        actual_amount=Decimal(str(order.total_amount or 0)),
        pay_method="FREE",  # 服务单已独立支付，配送单不再收款
        pay_amount=0,
        pay_type="PREPAID",
        status=1,
        status_text="待接单",
        order_kind="NORMAL",
        # 类型1也用多点模式：虚拟起点预完成，骑手端走 waypoint 分支直接到目的地
        is_multipoint=True,
        pickup_count=1,
        dropoff_count=1,
        done_pickups=1 if flow == 1 else 0,
        share_token=secrets.token_urlsafe(24)[:32],
    )
    dorder.save()

    pick_seq = 0
    drop_seq = 0
    for w in pts:
        if w["type"] == "PICKUP":
            pick_seq += 1
            seq = pick_seq
        else:
            drop_seq += 1
            seq = drop_seq
        no_code = w.get("no_code", False)
        pre_done = w.get("pre_done", False)
        code = "" if no_code else str(secrets.randbelow(10000)).zfill(4)
        OrderPoint.objects.create(
            order=dorder,
            seq=seq,
            type=w["type"],
            name=w.get("name", ""),
            address=w["address"],
            lat=w["lat"],
            lng=w["lng"],
            status=2 if pre_done else 0,
            pickup_code=code if w["type"] == "PICKUP" else "",
            receive_code=code if w["type"] == "DROPOFF" else "",
            contact_name=w.get("contact_name", ""),
            contact_mobile=w.get("contact_mobile", ""),
        )
    return dorder


def dispatch_service_order(order):
    """派单主入口（在 _finish_service_pay 事务内调用）。

    返回更新后的 order。所有分支都不抛异常给支付流程：派单失败一律回落大厅。
    """
    from django.utils import timezone

    # 类型1先落区（指定服务人员单也要落，便于数据完整）
    if order.flow_type == 1 and order.dest_lat is not None and order.dest_lng is not None:
        zone, _ = nearest_zone(order.dest_lat, order.dest_lng)
        if zone:
            order.dest_zone = zone

    # 创建配送单底座（类型2/3也建，骑手端流程页统一走 OrderFlowScreen）
    try:
        dorder = create_delivery_for_service(order)
        order.delivery_order = dorder
    except Exception:  # noqa: BLE001 派单底座失败不能阻塞支付到账
        dorder = None

    now = timezone.now()
    if order.flow_type == 1:
        provider, mode = pick_dispatch_provider(order)
        # 服务人员与骑手同一体系：必须有对应 RiderProfile 才能在骑手端看到配送单。
        # 若认证服务人员未建骑手档案，则回落大厅，避免"派了单但骑手看不到"。
        rider = None
        if provider:
            from .models import RiderProfile

            rider = RiderProfile.objects.filter(user=provider.user).first()
            if not rider:
                provider, mode = None, "HALL"
        order.assign_mode = mode
        order.assigned_at = now if provider else None
        order.provider = provider
        if provider and rider and dorder:
            dorder.rider = rider
            dorder.save(update_fields=["rider"])
    else:
        # 类型2/3：抢单大厅，不指定
        order.assign_mode = "HALL"
        order.provider = None

    order.save(update_fields=[
        "dest_zone", "delivery_order", "assign_mode", "assigned_at",
        "provider", "updated_at",
    ])
    return order


def sync_delivery_on_service_accept(service_order):
    """服务单被接单（ServiceOrder 1→2）时，同步推进关联配送单。

    类型1 派单时已把 rider 预绑定到 DeliveryOrder（status=1 待接单）；
    服务人员点「接单」后必须把同一张配送单推进到 status=2（进行中），
    否则 RN OrderFlowScreen 读到 status=1 会直接落到总结态、无法走流程。

    类型2/3 从抢单大厅接单时配送单 rider 为空，这里补绑 rider 再推进。

    必须在事务内调用（调用方 provider_order_action_view 已 atomic）。
    """
    dorder = service_order.delivery_order_id and service_order.delivery_order
    if not dorder or dorder.status != 1:
        return None
    provider = service_order.provider
    if provider and not dorder.rider_id:
        from .models import RiderProfile

        rider = RiderProfile.objects.filter(user=provider.user).first()
        if rider:
            dorder.rider = rider
    dorder.set_status(2)  # 进行中：补 accepted_at / status_text
    dorder.save()
    return dorder


def sync_service_order_on_delivery_done(delivery_order):
    """配送单完成（status=3）时，回写关联服务单为已完成（status=4）。

    服务人员端走统一 OrderFlowScreen，完成时只更新 DeliveryOrder；
    这里把完成态回写 ServiceOrder，释放 busy、累计服务次数、写用户消息，
    保证用户端订单详情 / 服务豆 / 后台列表与配送流程一致。幂等：仅 status<4 时处理。

    必须在事务内调用（调用方 rider_waypoint_verify_view 已 atomic）。
    """
    from django.db.models import F
    from django.utils import timezone

    from .service_models import ServiceMessage, ServiceOrder

    so = ServiceOrder.objects.filter(delivery_order=delivery_order).first()
    if not so or so.status >= 4:
        return None
    now = timezone.now()
    so.status = 4
    so.completed_at = now
    so.save(update_fields=["status", "completed_at", "updated_at"])
    provider = so.provider
    if provider:
        provider.busy = False
        provider.service_count = F("service_count") + 1
        provider.save(update_fields=["busy", "service_count", "updated_at"])
    ServiceMessage.objects.create(
        user=so.user,
        msg_type="ORDER",
        title="服务已完成",
        desc=f"{so.category_name} · {so.sub_name} 已完成，感谢您的使用",
        link=f"/pages/service/order-detail?id={so.id}",
    )
    return so
