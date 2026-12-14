import uuid
from enum import Enum
from datetime import datetime
from typing import Optional
from pydantic import BaseModel, Field


# ==================== 枚举 ====================

class UserType(str, Enum):
  UNVERIFIED = 'UNVERIFIED'
  INTERNAL = 'INTERNAL'
  EXTERNAL = 'EXTERNAL'


class UserStatus(str, Enum):
  PENDING = 'PENDING'    # 注册待审批
  ACTIVE = 'ACTIVE'      # 已通过，可登录
  DISABLED = 'DISABLED'  # 启用后被禁用


class ApplicationStatus(str, Enum):
  PENDING = 'pending'
  APPROVED = 'approved'
  REJECTED = 'rejected'


# ==================== 权限 ====================

class Permission(BaseModel):
  perm_key: str
  resource: str
  action: str
  description: str = ''


class Role(BaseModel):
  role_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
  name: str
  description: str = ''
  permissions: list[str] = []  # ['ai:chat', 'ai:knowledge', ...]
  is_builtin: bool = False
  created_at: datetime = Field(default_factory=datetime.now)
  updated_at: datetime = Field(default_factory=datetime.now)


# ==================== 用户 ====================

class User(BaseModel):
  user_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
  phone: str
  name: str = ''
  email: Optional[str] = None
  company: Optional[str] = None
  user_type: UserType = UserType.UNVERIFIED
  status: UserStatus = UserStatus.PENDING
  roles: list[str] = []
  permissions: list[str] = []
  created_at: datetime = Field(default_factory=datetime.now)
  last_login_at: Optional[datetime] = None
  last_login_ip: Optional[str] = None
  # 认证中心：绑定的综合管理平台账号（空 = 未绑定，查询时走默认平台账号）
  mgmt_username: str = ''
  mgmt_password_enc: str = ''
  # 综合管理平台人员档案（注册时/SSO 登录时从 mgmt 拉取持久化，用于用户/审批管理展示）
  mgmt_uid: str = ''          # mgmt 平台用户唯一 id
  dept_name: str = ''         # 部门
  # 飞书 IM 绑定（空 = 未绑定；open_id 非敏感，无需加密）
  lark_open_id: str = ''      # 飞书用户 open_id
  lark_name: str = ''         # 飞书昵称
  # 个人微信 iLink 绑定（空 = 未绑定）
  wechat_user_id: str = ''    # iLink 用户 id（形如 xxx@im.wechat）
  wechat_name: str = ''       # 微信昵称


class UserPublic(BaseModel):
  """返回给前端的用户信息 (不含敏感字段)"""
  user_id: str
  phone: str
  name: str
  email: Optional[str] = None
  company: Optional[str] = None
  user_type: UserType
  status: UserStatus
  roles: list[str] = []
  permissions: list[str] = []
  created_at: datetime
  mgmt_uid: str = ''
  dept_name: str = ''
  lark_bound: bool = False    # 飞书是否已绑定（open_id != ''）
  wechat_bound: bool = False  # 个人微信是否已绑定（wechat_user_id != ''）
  wechat_name: str = ''       # 微信昵称


# ==================== 权限申请 ====================

class RoleApplication(BaseModel):
  application_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
  user_id: str
  phone: str
  name: str
  requested_roles: list[str]
  reason: str
  status: ApplicationStatus = ApplicationStatus.PENDING
  reviewer_id: Optional[str] = None
  review_reason: Optional[str] = None
  reviewed_at: Optional[datetime] = None
  created_at: datetime = Field(default_factory=datetime.now)


# ==================== 审计日志 ====================

class AuditLog(BaseModel):
  log_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
  user_id: Optional[str] = None
  phone: Optional[str] = None
  action: str  # e.g., 'user.login', 'admin.approve', 'admin.reject'
  resource: str  # e.g., 'application', 'user', 'role'
  detail: str = ''
  ip: str = ''
  created_at: datetime = Field(default_factory=datetime.now)


# ==================== 预置权限清单 ====================

BUILTIN_PERMISSIONS: list[Permission] = [
  Permission(perm_key='ai:chat', resource='ai', action='chat', description='AI 对话'),
  Permission(perm_key='ai:knowledge', resource='ai', action='knowledge', description='知识库管理'),
  Permission(perm_key='ai:risk', resource='ai', action='risk', description='隐患识别'),
  Permission(perm_key='ai:fire_safety', resource='ai', action='fire_safety', description='消防配置'),
  Permission(perm_key='ai:video', resource='ai', action='video', description='视频生成'),
  Permission(perm_key='ai:agent', resource='ai', action='agent', description='AI Agent 对话'),
  Permission(perm_key='ai:analysis_report', resource='ai', action='analysis_report', description='分析报告'),
  Permission(perm_key='ai:change_notice', resource='ai', action='change_notice', description='日常运维 · 变更统计'),
  Permission(perm_key='ai:incident_stats', resource='ai', action='incident_stats', description='日常运维 · 事件统计'),
  Permission(perm_key='ai:change_forecast', resource='ai', action='change_forecast', description='日常运维 · 变更预报'),
  Permission(perm_key='ai:compliance_alarm', resource='ai', action='compliance_alarm', description='合规检查 · 告警不合规'),
  Permission(perm_key='ai:doc_update', resource='ai', action='doc_update', description='合规检查 · 文档更新'),
  Permission(perm_key='ai:infrared_quality', resource='ai', action='infrared_quality', description='合规检查 · 红外质量检测'),
  Permission(perm_key='ai:drill_audit', resource='ai', action='drill_audit', description='合规检查 · 应急演练审查'),
  Permission(perm_key='ai:supplier_compliance', resource='ai', action='supplier_compliance', description='合规检查 · 供应商服务'),
  Permission(perm_key='scheduled_task:manage', resource='scheduled_task', action='manage', description='定时任务管理'),
  Permission(perm_key='system:admin', resource='system', action='admin', description='系统管理'),
]


# ==================== 预置角色 ====================

BUILTIN_ROLES: list[dict] = [
  {
    'role_id': 'admin',
    'name': '管理员',
    'description': '拥有所有 AI 能力和系统管理权限',
    'permissions': ['system:admin', 'ai:chat', 'ai:agent', 'ai:knowledge', 'ai:risk', 'ai:fire_safety', 'ai:video', 'scheduled_task:manage',
                    'ai:analysis_report', 'ai:change_notice', 'ai:incident_stats', 'ai:change_forecast',
                    'ai:compliance_alarm', 'ai:doc_update', 'ai:infrared_quality', 'ai:drill_audit', 'ai:supplier_compliance'],
    'is_builtin': True,
  },
  {
    'role_id': 'user',
    'name': '普通用户',
    'description': '新用户默认角色，仅可 AI 对话',
    'permissions': ['ai:chat'],
    'is_builtin': True,
  },
  {
    'role_id': 'power_user',
    'name': '全功能用户',
    'description': '可使用全部 AI 功能（知识库、隐患识别、消防配置、视频生成）',
    'permissions': ['ai:chat', 'ai:agent', 'ai:knowledge', 'ai:risk', 'ai:fire_safety', 'ai:video',
                    'ai:analysis_report', 'ai:change_notice', 'ai:incident_stats', 'ai:change_forecast',
                    'ai:compliance_alarm', 'ai:doc_update', 'ai:infrared_quality', 'ai:drill_audit', 'ai:supplier_compliance'],
    'is_builtin': True,
  },
  {
    'role_id': 'dc_operator',
    'name': '数据中心运维',
    'description': '可使用 AI Agent 对话和 DCIM 工具查询',
    'permissions': ['ai:chat', 'ai:agent', 'ai:knowledge',
                    'ai:analysis_report', 'ai:change_notice', 'ai:incident_stats', 'ai:change_forecast',
                    'ai:compliance_alarm', 'ai:doc_update', 'ai:infrared_quality', 'ai:drill_audit', 'ai:supplier_compliance'],
    'is_builtin': True,
  },
]
