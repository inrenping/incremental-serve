import time
import json
from enum import Enum
from typing import Optional
from datetime import datetime

from sqlalchemy import desc, text, func
from sqlalchemy.orm import Session
from fastapi import APIRouter, Depends, HTTPException, status

from app.core.security import get_current_user
from app.db.session import get_db
from app.models.base_activity import BaseActivity
from app.models.base_connect import BaseConnect
from app.models.supabase_file import SupabaseFile
from app.models.user import User

from app.services import (
    base_connect_service,
    base_activity_service,
    coros_service,
    garmin_service,
    suunto_service,
    quick_sync_service,
)
from app.services import sync_run_service
from app.utils.activity_type_config import ACTIVITY_CONFIG
from pydantic import BaseModel

router = APIRouter()


class ActionType(str, Enum):
    ADD = "add"
    UPDATE = "update"


class LoginRequest(BaseModel):
    """登录请求模型"""

    id: int
    region: str
    email: str
    password: str
    action: ActionType
    master: Optional[bool] = False
    source_type: Optional[str] = None


class ReorderConnectsRequest(BaseModel):
    """账号排序请求模型"""

    connect_ids: list[int]


@router.get("/health")
def health(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
        return {"status": "UP", "database": "OK"}
    except Exception as e:
        # 如果数据库连接断开或报错，直接抛出 500 异常
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Database connection failed: {str(e)}",
        )


@router.get("/getConnectConfigs")
def get_connect_config(
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """
    获取当前用户的连接配置。
    """
    connect_configs = base_connect_service.get_connects(db, current_user)
    return connect_configs


@router.post("/reorderConnectConfigs")
def reorder_connect_configs(
    payload: ReorderConnectsRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    按前端拖拽提交的顺序持久化账号展示排序。

    所有页面的账号下拉框都复用 getConnectConfigs 的返回顺序，
    所以这里改一次，全站下拉框顺序即同步。

    Args:
        payload (ReorderConnectsRequest): 有序的 connect id 列表。
        current_user (User): 当前认证用户。
        db (Session): 数据库会话。
    Returns:
        list: 重排后的账号连接配置列表。
    """
    return base_connect_service.reorder_connects(
        db, current_user, payload.connect_ids
    )


@router.get("/testConnect")
def test_connect(
    id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """测试连接"""
    return base_connect_service.test_connect(id, db, current_user)


@router.post("/login")
def login(
    login_request: LoginRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    登录并将认证信息存入数据库。
    成功后将保存 accessToken 到对应的连接表中。
    """
    # 查找现有连接（通过用户ID、账号、平台类型与区域）
    # source_type 优先用前端显式传入；旧版前端不传时按 region 推导（coros / garmin），
    # 与 perform_login 的路由逻辑保持一致。新增 suunto 后必须带 source_type 区分，
    # 否则 garmin 的 region='cn' 会与 suunto 的 region='cn' 在去重里撞车。
    source_type = login_request.source_type
    if not source_type:
        source_type = "coros" if login_request.region == "coros" else "garmin"
    existing_connect = (
        db.query(BaseConnect)
        .filter(
            BaseConnect.user_id == current_user.id,
            BaseConnect.account == login_request.email,
            BaseConnect.source_type == source_type,
            BaseConnect.region == login_request.region,
        )
        .first()
    )

    # 根据 action 执行不同的逻辑
    if login_request.action == ActionType.ADD:
        # add 场景：校验是否已存在，存在则拦截
        if existing_connect:
            return {"status": "error", "message": "该账号已存在，请不要重复添加。"}
    elif login_request.action == ActionType.UPDATE:
        # update 场景：校验是否已存在，不存在则拦截
        if not existing_connect:
            return {"status": "error", "message": "该账号不存在，无法执行更新操作。"}

    # 执行登录操作
    base_connect = base_connect_service.perform_login(
        id=login_request.id,
        email=login_request.email,
        password=login_request.password,
        region=login_request.region,
        source_type=source_type,
        db=db,
        current_user=current_user,
    )
    if not base_connect:
        return {"status": "error", "message": "登录失败"}
    else:
        # 先把其他账号的 master 置为 False
        db.query(BaseConnect).filter(
            BaseConnect.user_id == current_user.id,
            BaseConnect.id != base_connect.id,
        ).update({"master": False}, synchronize_session=False)
        # 更新是否主数据源字段
        base_connect.master = login_request.master
        db.commit()
        db.refresh(base_connect)
        return {"status": "success", "message": "登录成功", "data": base_connect.id}


@router.post("/relogin")
def relogin_connect(
    connect_id: int = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    重新登录指定的第三方平台连接并更新认证信息。
    成功后将更新 accessToken 或其他凭证到对应的 BaseConnect 记录中。
    Args:
        connect_id (int, optional): 要重新登录的连接ID。如果为空，则无法重新登录。
        current_user (User): 当前认证用户。
        db (Session): 数据库会话。
    Returns:
        dict: 包含状态、消息和更新后的连接ID。
    """
    if not connect_id:
        return {"status": "error", "message": "缺少 connect_id 参数，无法重新登录。"}
    base_connect = base_connect_service.perform_relogin(connect_id, db, current_user)
    if not base_connect:
        return {"status": "error", "message": "重新登录失败"}
    return {"status": "success", "message": "重新登录成功", "data": base_connect.id}


@router.get("/getActivitiesByPage")
def get_activities_by_page(
    connect_id: int,
    page_size: int = 10,
    page_count: int = 1,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    sport_types: Optional[str] = None,
    name: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # 1. 校验连接凭证
    base_connect = (
        db.query(BaseConnect)
        .filter(BaseConnect.id == connect_id, BaseConnect.user_id == current_user.id)
        .first()
    )
    if not base_connect:
        return {"status": "success", "data": [], "total": 0}

    # 2. 构建基础查询
    query = db.query(BaseActivity).filter(
        BaseActivity.user_id == current_user.id,
        BaseActivity.base_connect_id == base_connect.id,
    )

    # 3. 组合时间过滤条件
    if start_date:
        query = query.filter(BaseActivity.start_time_local >= start_date)
    if end_date:
        # 纯日期(YYYY-MM-DD)当作当天结束，避免漏掉 end_date 当天全部活动
        _end = end_date if len(end_date) > 10 else end_date + " 23:59:59"
        query = query.filter(BaseActivity.start_time_local <= _end)

    # 4. 增加运动类型过滤 (支持多选，逗号分隔)
    if sport_types:
        key_list = [t.strip() for t in sport_types.split(",")]
        # 从配置中查找对应的 key (整数)
        key_list.extend(
            [item["name"] for item in ACTIVITY_CONFIG if item["key"] in key_list]
        )
        # 将 key 和 name 都放入查询条件 (满足任意一个即可)
        query = query.filter(BaseActivity.sport_type_raw.in_(key_list))

    # 5. 增加名称模糊搜索 (同时匹配 name 和 activity_name)
    if name:
        search_pattern = f"%{name}%"
        query = query.filter(BaseActivity.activity_name.ilike(search_pattern))

    # 6. 计算符合条件的总条数
    total = query.count()

    # 7. 执行分页与排序查询
    result = (
        query.order_by(desc(BaseActivity.start_time_local))
        .limit(page_size)
        .offset((page_count - 1) * page_size)
        .all()
    )

    return {"status": "success", "data": result, "total": total}


@router.get("/getActivitiesByPageWithFiles")
def get_activities_by_page_with_files(
    connect_id: int,
    page_size: int = 10,
    page_count: int = 1,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    sport_types: Optional[str] = None,
    name: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # 1. 校验连接凭证
    base_connect = (
        db.query(BaseConnect)
        .filter(BaseConnect.id == connect_id, BaseConnect.user_id == current_user.id)
        .first()
    )
    if not base_connect:
        return {"status": "success", "data": [], "total": 0}

    # 2. 构建基础查询，左连接 t_supabase_files
    query = (
        db.query(
            BaseActivity,
            SupabaseFile.name.label("file_name"),
            SupabaseFile.size.label("file_size"),
        )
        .outerjoin(
            SupabaseFile,
            text(
                "regexp_replace(t_supabase_files.name, '\\.[^.]+$', '') = t_base_activity.activity_id"
            ),
        )
        .filter(
            BaseActivity.user_id == current_user.id,
            BaseActivity.base_connect_id == base_connect.id,
        )
    )

    # 3. 组合时间过滤条件
    if start_date:
        query = query.filter(BaseActivity.start_time_local >= start_date)
    if end_date:
        # 纯日期(YYYY-MM-DD)当作当天结束，避免漏掉 end_date 当天全部活动
        _end = end_date if len(end_date) > 10 else end_date + " 23:59:59"
        query = query.filter(BaseActivity.start_time_local <= _end)

    # 4. 增加运动类型过滤 (支持多选，逗号分隔)
    if sport_types:
        key_list = [t.strip() for t in sport_types.split(",")]
        key_list.extend(
            [item["name"] for item in ACTIVITY_CONFIG if item["key"] in key_list]
        )
        query = query.filter(BaseActivity.sport_type_raw.in_(key_list))

    # 5. 增加名称模糊搜索
    if name:
        search_pattern = f"%{name}%"
        query = query.filter(BaseActivity.activity_name.ilike(search_pattern))

    # 6. 计算符合条件的总条数
    total = query.count()

    # 7. 执行分页与排序查询
    result = (
        query.order_by(desc(BaseActivity.start_time_local))
        .limit(page_size)
        .offset((page_count - 1) * page_size)
        .all()
    )

    # 8. 组装返回数据，把 file_name 合并到 activity 的 dict 中
    data = []
    for activity, file_name, file_size in result:
        activity_dict = {
            column.name: getattr(activity, column.name)
            for column in activity.__table__.columns
        }
        activity_dict["file_name"] = file_name
        activity_dict["file_size"] = file_size
        data.append(activity_dict)

    return {"status": "success", "data": data, "total": total}


@router.get("/getActivity")
def get_activity(
    id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    activity = (
        db.query(BaseActivity)
        .filter(
            BaseActivity.user_id == current_user.id,
            BaseActivity.id == id,
        )
        .first()
    )
    if not activity:
        raise HTTPException(status_code=404, detail="未找到对应的活动记录")
    return {"status": "success", "data": activity}


@router.post("/pullFullActivities")
def pull_full_activities(
    connect_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    全量获取运动记录并保存到本地数据库。
    采用分页拉取逻辑，通过 labelId 进行去重判断。
    """
    return base_activity_service.pull_full_activities(
        connect_id=connect_id, incremental=False, db=db, current_user=current_user
    )


@router.post("/pullNewActivities")
def pull_new_activities(
    connect_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    全量获取高驰运动记录并保存到本地数据库。
    采用分页拉取逻辑，通过 labelId 进行去重判断。
    """
    return base_activity_service.pull_full_activities(
        connect_id=connect_id, incremental=True, db=db, current_user=current_user
    )


@router.get("/downloadActivity/{id}")
def download_activity(
    id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    通过 activity_id 定位具体的运动记录，并返回文件内容。
    """
    return base_activity_service.download_activity(id, db, current_user)


@router.post("/uploadActivity2Target/{activity_id}/{target_connect_id}")
def upload_activity_to_target(
    activity_id: int,
    target_connect_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    从活动所属区域下载 FIT，上传到另一个账号
    """
    return base_activity_service.upload_activity_to_target(
        activity_id=activity_id,
        target_connect_id=target_connect_id,
        db=db,
        current_user=current_user,
    )


class TaskRequest(BaseModel):
    source_id: int
    target_id: int
    count: int = 10


@router.post("/execute2")
def execute_task2(
    request: TaskRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    数据同步（不写库）：从源平台 A 拉取最新 count 条运动，与目标平台 B 最新 count 条比较，
    将 A 有而 B 没有的运动下载 FIT 并上传到 B，执行完成后直接返回 JSON 汇总结果。
    """
    return quick_sync_service.run_quick_sync(
        db, current_user, request.source_id, request.target_id, request.count
    )


@router.get("/syncRuns")
def list_sync_runs(
    limit: int = 10,
    page: int = 1,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """查询当前用户的一键同步批次列表（分页）。"""
    runs, total = sync_run_service.list_runs(db, current_user, limit, page)
    # 区域不在 t_sync_run 上，按 source/target_connect_id 回查 t_base_connect 补上，
    # 供前端展示「佳明·中国区」「颂拓·国际区」这类区分（高驰无区域概念，返回 coros）。
    region_map = sync_run_service.get_region_map(db, runs)
    data = [
        {
            "id": r.id,
            "source_platform": r.source_platform,
            "source_account": r.source_account,
            "source_region": region_map.get(r.source_connect_id),
            "target_platform": r.target_platform,
            "target_account": r.target_account,
            "target_region": region_map.get(r.target_connect_id),
            "window_size": r.window_size,
            "diff_count": r.diff_count,
            "uploaded_count": r.uploaded_count,
            "duplicated_count": r.skipped_count,
            "failed_count": r.failed_count,
            "status": r.status,
            "task_id": r.task_id,
            "trigger_mode": r.trigger_mode,
            "started_at": r.started_at.isoformat() if r.started_at else None,
            "finished_at": r.finished_at.isoformat() if r.finished_at else None,
            "duration_ms": r.duration_ms,
        }
        for r in runs
    ]
    return {
        "status": "success",
        "message": "查询成功",
        "data": data,
        "total": total,
        "page": page,
        "limit": limit,
    }


@router.get("/syncRuns/{run_id}/items")
def list_sync_run_items(
    run_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """查询某次同步批次的明细记录。"""
    run = sync_run_service.get_run(db, current_user, run_id)
    if not run:
        return {"status": "error", "message": f"批次 {run_id} 不存在或无权限访问"}
    items = sync_run_service.list_items(db, run_id)
    data = [
        {
            "id": it.id,
            "activity_id": it.activity_id,
            "activity_name": it.activity_name,
            "sport_type_raw": it.sport_type_raw,
            "start_time_local": (
                it.start_time_local.isoformat() if it.start_time_local else None
            ),
            "distance_meters": (
                float(it.distance_meters) if it.distance_meters is not None else None
            ),
            "filename": it.filename,
            "status": it.status,
            "message": it.message,
            "target_activity_id": it.target_activity_id,
            "synced_at": it.synced_at.isoformat() if it.synced_at else None,
        }
        for it in items
    ]
    return {"status": "success", "message": "查询成功", "data": data}


def log_stream_generator(
    source_id: int,
    target_id: int,
    count: int = 10,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    负责在长连接中，源源不断地 yield 推送数据给客户端。
    注意：这里必须遵循 SSE 格式 => data: <你的字符串数据>\n\n
    """
    if source_id == target_id:
        yield f'data: {json.dumps({"level": "info", "message": f"❌ 两个账号相同不需要同步"}, ensure_ascii=False)}\n\n'

        return
    try:

        yield f'data: {json.dumps({"level": "info", "message": f"🔔 [0/7][[0/7][Task-{current_user.id}-{source_id}-{target_id}] 正在构建同步任务Task-{current_user.id}-{source_id}-{target_id}] 正在构建同步任务"}, ensure_ascii=False)}\n\n'

        time.sleep(0.5)

        source_config = (
            db.query(BaseConnect)
            .filter(BaseConnect.id == source_id, BaseConnect.user_id == current_user.id)
            .first()
        )
        if not source_config:
            yield f'data: {json.dumps({"level": "error", "message": f"❌ [1/7] 未找到源平台 {source_id} 的连接配置"}, ensure_ascii=False)}\n\n'
            return

        yield f'data: {json.dumps({"level": "info", "message": f"🤖 [1/7]源平台{ source_id } 鉴权"}, ensure_ascii=False)}\n\n'
        source_config = base_connect_service.perform_relogin(
            source_id, db, current_user
        )
        if not source_config:
            yield f'data: {json.dumps({"level": "error", "message": f"❌ [1/7]源平台{ source_id } 鉴权失败"}, ensure_ascii=False)}\n\n'
            return
        yield f'data: {json.dumps({"level": "success", "message": f"🤖 [1/7]源平台{ source_id } 鉴权通过"}, ensure_ascii=False)}\n\n'
        time.sleep(1)
        yield f'data: {json.dumps({"level": "info", "message": f"🏗️ [2/7]源平台{ source_id } 开始增量同步数据"}, ensure_ascii=False)}\n\n'
        source_sync_result = base_activity_service.pull_full_activities(
            connect_id=source_id, incremental=True, db=db, current_user=current_user
        )
        time.sleep(10)
        if source_sync_result.get("status") == "success":
            yield f'data: {json.dumps({"level": "success", "message": f"🏗️ [2/7]源平台{ source_id } 增量同步数据成功"}, ensure_ascii=False)}\n\n'
        else:
            yield f'data: {json.dumps({"level": "error", "message": f"❌ [2/7]源平台{ source_id } 增量同步数据失败"}, ensure_ascii=False)}\n\n'
            return
        yield f'data: {json.dumps({"level": "info", "message": f"📦 [3/7]源平台{ source_id } 开始获取最新 {count} 条数据"}, ensure_ascii=False)}\n\n'
        source_activities = (
            db.query(BaseActivity)
            .filter(
                BaseActivity.base_connect_id == source_id,
                BaseActivity.user_id == current_user.id,
            )
            .order_by(desc(BaseActivity.start_time_local))
            .limit(count)
            .all()
        )
        if not source_activities:
            yield f'data: {json.dumps({"level": "error", "message": f"❌ [3/7]源平台{ source_id } 获取最新 {count} 条数据失败"}, ensure_ascii=False)}\n\n'
            return
        else:
            yield f'data: {json.dumps({"level": "success", "message": f"📦 [3/7]源平台{ source_id } 获取最新 {count} 条数据成功"}, ensure_ascii=False)}\n\n'

        target_config = base_connect_service.perform_relogin(
            target_id, db, current_user
        )
        if not target_config:
            yield f'data: {json.dumps({"level": "error", "message": f"❌ [4/7]目标平台{ target_id } 鉴权失败"}, ensure_ascii=False)}\n\n'
            return
        yield f'data: {json.dumps({"level": "success", "message": f"🤖 [4/7]目标平台{ target_id } 鉴权通过"}, ensure_ascii=False)}\n\n'

        yield f'data: {json.dumps({"level": "info", "message": f"🏗️ [5/7]目标平台{ target_id } 开始增量同步数据"}, ensure_ascii=False)}\n\n'
        target_sync_result = base_activity_service.pull_full_activities(
            connect_id=target_id, incremental=True, db=db, current_user=current_user
        )
        if target_sync_result.get("status") == "success":
            yield f'data: {json.dumps({"level": "success", "message": f"🏗️ [5/7]目标平台{ target_id } 增量同步数据成功"}, ensure_ascii=False)}\n\n'
        else:
            yield f'data: {json.dumps({"level": "error", "message": f"❌ [5/7]目标平台{ target_id } 增量同步数据失败"}, ensure_ascii=False)}\n\n'
            return
        yield f'data: {json.dumps({"level": "info", "message": f"📦 [6/7]目标平台{ target_id } 开始获取最新 {count} 条数据"}, ensure_ascii=False)}\n\n'
        target_activities = (
            db.query(BaseActivity)
            .filter(
                BaseActivity.base_connect_id == target_id,
                BaseActivity.user_id == current_user.id,
            )
            .order_by(desc(BaseActivity.start_time_local))
            .limit(count)
            .all()
        )
        if not target_activities:
            yield f'data: {json.dumps({"level": "error", "message": f"❌ [6/7]目标平台{ target_id } 获取最新 {count} 条数据失败"}, ensure_ascii=False)}\n\n'
            return
        else:
            yield f'data: {json.dumps({"level": "success", "message": f"📦 [6/7]目标平台{ target_id } 获取最新 {count} 条数据成功"}, ensure_ascii=False)}\n\n'

        yield f'data: {json.dumps({"level": "info", "message": f"✨ [5/7]开始比较两个平台最新的 {count} 条数据"}, ensure_ascii=False)}\n\n'

        intersection = []  # 两个平台都有且运动特征一致的记录（交集）
        diff_source_only = []  # 源平台独有，需要同步到目标平台的数据

        # 用一个集合来记录目标平台中哪些数据已经被成功匹配了
        matched_target_ids = set()

        # 外层循环：遍历源平台
        for item_a in source_activities:
            is_matched = False

            # 内层循环：遍历目标平台
            for item_b in target_activities:
                # 如果目标平台的这条记录已经被别的运动匹配过了，直接跳过
                if item_b.activity_id in matched_target_ids:
                    continue

                if base_activity_service.is_same_activity(item_a, item_b):
                    print(
                        f"✨ 属性比对成功：源平台[{item_a.activity_id}] 与 目标平台[{item_b.activity_id}] 为同一运动"
                    )
                    intersection.append({"source": item_a, "target": item_b})

                    # 标记这条目标平台数据已被消耗
                    matched_target_ids.add(item_b.activity_id)
                    is_matched = True
                    break

            # 如果内层循环全部跑完，源平台这条数据依然没有找到匹配的目标，说明是源平台独有的
            if not is_matched:
                print(
                    f"📌 源平台[{item_a.activity_id}] 在目标平台没有找到匹配的运动，归为源平台 {source_id} 独有"
                )
                diff_source_only.append(item_a)

        yield f'data: {json.dumps({"level": "info", "message": f"✨ [5/7]筛选之后得到 源平台 {source_id} 有 {len(diff_source_only)} 条需要上传的数据"}, ensure_ascii=False)}\n\n'

        if len(diff_source_only) == 0:
            yield f'data: {json.dumps({"level": "info", "message": f"✨ [5/7]源平台没有需要上传的数据，完成同步"}, ensure_ascii=False)}\n\n'
            return
        if len(diff_source_only) > 0:
            yield f'data: {json.dumps({"level": "info", "message": f"📦 [6/7]开始从源平台 {source_id} 下载 {len(diff_source_only)} 条记录"}, ensure_ascii=False)}\n\n'

        source_file_list = []
        for source_item in diff_source_only:
            if source_item.source_type == "coros":
                file_data, filename = coros_service.download_coros_activity_response(
                    activity_id=source_item.id,
                    connect_id=source_id,
                    db=db,
                    current_user=current_user,
                )
                source_file_list.append((file_data.content, filename))
            elif source_item.source_type == "suunto":
                file_response, filename = suunto_service.download_suunto_activity_response(
                    activity_id=source_item.id,
                    connect_id=source_id,
                    db=db,
                    current_user=current_user,
                )
                source_file_list.append((file_response.content, filename))
            else:
                file_data = coros_service._download_garmin_activity(
                    activity=source_item,
                    garmin_config=source_config,
                    current_user=current_user,
                )
                source_file_list.append((file_data, str(source_item.activity_id)))

        yield f'data: {json.dumps({"level": "success", "message": f"📦 [6/7]从源平台 {source_id} 下载 {len(diff_source_only)} 条记录完成"}, ensure_ascii=False)}\n\n'

        yield f'data: {json.dumps({"level": "info", "message": f"🚀 [7/7]向目标平台 {target_id} 上传 {len(diff_source_only)} 条记录"}, ensure_ascii=False)}\n\n'
        for source_file, filename in source_file_list:
            if target_config.source_type == "coros":
                upload_result = coros_service._upload_fit_zip_to_coros(
                    db, current_user, target_config, source_file, filename
                )
            elif target_config.source_type == "garmin":
                upload_result = garmin_service._upload_file_to_garmin(
                    current_user=current_user,
                    db=db,
                    target_config=target_config,
                    file_data=source_file,
                    filename=filename,
                )
            elif target_config.source_type == "suunto":
                try:
                    upload_result = suunto_service.upload_fit_to_suunto(
                        target_config,
                        source_file,
                        db=db,
                        current_user=current_user,
                    )
                except Exception as e:
                    upload_result = {
                        "status": "error",
                        "message": f"上传到颂拓失败: {str(e)}",
                    }
            else:
                upload_result = {
                    "status": "error",
                    "message": f"不支持的目标平台类型: {target_config.source_type}",
                }
            yield f'data: {json.dumps({"level": "info", "message": f"上传文件 {filename} 结果: {json.dumps(upload_result, ensure_ascii=False)}"}, ensure_ascii=False)}\n\n'
        yield f'data: {json.dumps({"level": "success", "message": f"🚀 [7/7]向目标平台 {target_id} 上传 {len(diff_source_only)} 条记录成功"}, ensure_ascii=False)}\n\n'
        # 推送所有任务结束的暗号

        yield "data: [DONE]\n\n"

    except GeneratorExit:
        print(
            f"🛑 检测到客户端中断了连接，任务 [Task-{current_user.id}-{source_id}-{target_id}] 的流式推送已停止。"
        )
        raise


@router.post("/cacheActivityFit/{activity_id}")
def cache_activity_fit(
    activity_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    将单个活动的 FIT 文件上传到对象存储，并记录到 t_supabase_files 表。
    """
    return base_activity_service.cache_activity_fit_to_storage(
        activity_id=activity_id,
        db=db,
        current_user=current_user,
    )


@router.post("/parseRunFit/{activity_id}")
def parse_run_fit(
    activity_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    手动触发：解析单个活动的 FIT 文件，落地每公里分段(t_run_split)
    与每秒点位(t_run_record)。幂等，可重复触发。

    仅支持 Garmin 跑步类活动；非跑步类返回 400。
    """
    activity = (
        db.query(BaseActivity)
        .filter(
            BaseActivity.user_id == current_user.id,
            BaseActivity.id == activity_id,
        )
        .first()
    )
    if not activity:
        raise HTTPException(status_code=404, detail="未找到对应的活动记录")

    from app.services.run_fit_parser import parse_and_save_activity

    try:
        return {"status": "success", **parse_and_save_activity(db, activity, current_user)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        db.rollback()
        print(f"[parseRunFit] 解析失败 activity_id={activity_id}: {e}")
        raise HTTPException(status_code=500, detail=f"FIT 解析失败: {str(e)}")


@router.get("/getRunFit/{activity_id}")
def get_run_fit(
    activity_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    查询单个活动的跑步明细：每公里分段 + 每秒点位。
    """
    activity = (
        db.query(BaseActivity)
        .filter(
            BaseActivity.user_id == current_user.id,
            BaseActivity.id == activity_id,
        )
        .first()
    )
    if not activity:
        raise HTTPException(status_code=404, detail="未找到对应的活动记录")

    from app.models.run_record import RunRecord
    from app.models.run_split import RunSplit

    splits = (
        db.query(RunSplit)
        .filter(RunSplit.base_activity_id == activity_id)
        .order_by(RunSplit.lap_index)
        .all()
    )
    records = (
        db.query(RunRecord)
        .filter(RunRecord.base_activity_id == activity_id)
        .order_by(RunRecord.timestamp)
        .all()
    )
    return {
        "activity_id": activity_id,
        "splits": [
            {
                "lap_index": s.lap_index,
                "start_time": s.start_time.isoformat() if s.start_time else None,
                "distance_m": float(s.distance_m) if s.distance_m is not None else None,
                "duration_s": float(s.duration_s) if s.duration_s is not None else None,
                "pace_s": float(s.pace_s) if s.pace_s is not None else None,
                "avg_hr": s.avg_hr,
                "max_hr": s.max_hr,
                "elevation_gain": float(s.elevation_gain) if s.elevation_gain is not None else None,
                "avg_cadence": s.avg_cadence,
            }
            for s in splits
        ],
        "records": [
            {
                "timestamp": r.timestamp.isoformat() if r.timestamp else None,
                "hr": r.hr,
                "speed": float(r.speed) if r.speed is not None else None,
                "elevation": float(r.elevation) if r.elevation is not None else None,
            }
            for r in records
        ],
        "split_count": len(splits),
        "record_count": len(records),
    }


@router.get("/getRunFitTrack/{activity_id}")
def get_run_fit_track(
    activity_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    查询单个活动的轨迹折线（纯 SVG 渲染用，WGS84 十进制度）。

    - polyline：抽稀后的 [lat, lon] 点序列（上限 1200 点）
    - start / end：起终点坐标
    - km_markers：每公里 marker 坐标（按 t_run_split.start_time 对齐最近 record）
    """
    import bisect

    from app.models.run_record import RunRecord
    from app.models.run_split import RunSplit

    activity = (
        db.query(BaseActivity)
        .filter(
            BaseActivity.user_id == current_user.id,
            BaseActivity.id == activity_id,
        )
        .first()
    )
    if not activity:
        raise HTTPException(status_code=404, detail="未找到对应的活动记录")

    points = (
        db.query(RunRecord.latitude, RunRecord.longitude, RunRecord.timestamp)
        .filter(
            RunRecord.base_activity_id == activity_id,
            RunRecord.latitude.isnot(None),
            RunRecord.longitude.isnot(None),
        )
        .order_by(RunRecord.timestamp)
        .all()
    )
    if not points:
        return {
            "activity_id": activity_id,
            "polyline": [],
            "start": None,
            "end": None,
            "km_markers": [],
            "point_count": 0,
        }

    # 抽稀：点数超过上限时按步长取样（保留首尾）
    max_points = 1200
    stride = max(1, -(-len(points) // max_points))
    sampled = points[::stride]
    if sampled[-1] is not points[-1]:
        sampled.append(points[-1])

    polyline = [[float(p.latitude), float(p.longitude)] for p in sampled]
    start = [float(points[0].latitude), float(points[0].longitude)]
    end = [float(points[-1].latitude), float(points[-1].longitude)]

    # 每公里 marker：取该段起跑时刻最近的 record 坐标
    km_markers = []
    splits = (
        db.query(RunSplit)
        .filter(RunSplit.base_activity_id == activity_id)
        .order_by(RunSplit.lap_index)
        .all()
    )
    if splits:
        ts_list = [p.timestamp for p in points]
        for s in splits:
            if s.start_time is None:
                continue
            idx = bisect.bisect_left(ts_list, s.start_time)
            candidates = [idx - 1, idx]
            best = None
            best_diff = None
            for i in candidates:
                if 0 <= i < len(points):
                    diff = abs((points[i].timestamp - s.start_time).total_seconds())
                    if best_diff is None or diff < best_diff:
                        best_diff = diff
                        best = i
            if best is not None:
                km_markers.append(
                    {
                        "lap_index": s.lap_index,
                        "lat": float(points[best].latitude),
                        "lon": float(points[best].longitude),
                    }
                )

    return {
        "activity_id": activity_id,
        "polyline": polyline,
        "start": start,
        "end": end,
        "km_markers": km_markers,
        "point_count": len(points),
    }


@router.get("/batchUploadFitToStorage")
def batch_upload_fit_to_storage(
    limit: int = None,
    db: Session = Depends(get_db),
):
    """
    批量上传所有 VIP 用户的 FIT 文件到对象存储。
    已存在的文件会跳过。

    Args:
        limit: 限制上传数量，不传则上传所有
    """
    return base_activity_service.batch_upload_fit_to_storage(db, limit)


@router.get("/getRunningTotal")
def get_running_total(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    获取当前用户的月跑量和年跑量
    只统计主账号（BaseConnect.master = True）的跑步数据
    跑步类型包括：running, treadmill_running, trail_running, track_running, indoor_running
    """
    # 1. 获取当前用户的主账号连接
    master_connect = (
        db.query(BaseConnect)
        .filter(
            BaseConnect.user_id == current_user.id,
            BaseConnect.master == True,
        )
        .first()
    )

    if not master_connect:
        return {
            "status": "success",
            "data": {
                "monthly_total": 0,
                "yearly_total": 0,
                # 明确告知前端：不是数据为 0，而是没设主账号，前端应提示而非展示假 0
                "no_master": True,
            },
        }

    # 2. 定义跑步类型列表
    running_types = [
        "running",
        "treadmill_running",
        "trail_running",
        "track_running",
        "indoor_running",
        "100",
        "101",
        "102",
        "103",
    ]

    # 3. 获取当前时间
    now = datetime.now()
    current_year = now.year
    current_month = now.month

    # 4. 查询年跑量（当前年所有跑步数据）
    yearly_activities = (
        db.query(BaseActivity)
        .filter(
            BaseActivity.user_id == current_user.id,
            BaseActivity.base_connect_id == master_connect.id,
            BaseActivity.sport_type_raw.in_(running_types),
            func.extract("year", BaseActivity.start_time_local) == current_year,
        )
        .all()
    )

    yearly_total = (
        sum(
            float(activity.distance_meters)
            for activity in yearly_activities
            if activity.distance_meters is not None
        )
        or 0
    )
    yearly_count = len(yearly_activities)  # 年跑步次数
    yearly_duration = (
        sum(
            float(activity.duration_seconds)
            for activity in yearly_activities
            if activity.duration_seconds is not None
        )
        / 3600
        if yearly_activities
        else 0
    )  # 年累计时间（小时）

    # 5. 查询月跑量（当前月所有跑步数据）
    monthly_activities = (
        db.query(BaseActivity)
        .filter(
            BaseActivity.user_id == current_user.id,
            BaseActivity.base_connect_id == master_connect.id,
            BaseActivity.sport_type_raw.in_(running_types),
            func.extract("year", BaseActivity.start_time_local) == current_year,
            func.extract("month", BaseActivity.start_time_local) == current_month,
        )
        .all()
    )

    monthly_total = (
        sum(
            float(activity.distance_meters)
            for activity in monthly_activities
            if activity.distance_meters is not None
        )
        or 0
    )
    monthly_count = len(monthly_activities)  # 月跑步次数
    monthly_duration = (
        sum(
            float(activity.duration_seconds)
            for activity in monthly_activities
            if activity.duration_seconds is not None
        )
        / 3600
        if monthly_activities
        else 0
    )  # 月累计时间（小时）

    # 6. 计算目标和完成度（公里为单位）
    # 年目标优先取用户设置，未设置时默认当年年份（如 2026 公里）
    yearly_target = current_user.yearly_target or current_year
    monthly_target = yearly_target / 12  # 月目标

    # 转换为公里
    monthly_total_km = monthly_total / 1000 if monthly_total else 0
    yearly_total_km = yearly_total / 1000 if yearly_total else 0

    return {
        "status": "success",
        "data": {
            "monthly_total": round(
                monthly_total_km or 0, 2
            ),  # 月跑量（公里，保留2位小数）
            "monthly_target": round(monthly_target, 2),  # 月目标（公里，保留2位小数）
            "monthly_count": monthly_count,  # 月跑步次数
            "monthly_duration": round(
                monthly_duration or 0, 2
            ),  # 月累计时间（小时，保留2位小数）
            "yearly_total": round(
                yearly_total_km or 0, 2
            ),  # 年跑量（公里，保留2位小数）
            "yearly_target": yearly_target,  # 年目标（2026公里）
            "yearly_count": yearly_count,  # 年跑步次数
            "yearly_duration": round(
                yearly_duration or 0, 2
            ),  # 年累计时间（小时，保留2位小数）
        },
    }
