"""安防平台接入（海康 iSecure Center · Artemis OpenAPI）。

分层（详见 docs/features/security-hikvision-integration.md）：
- config/signing/http  —— L0 传输：每园区独立实例 + AK/SK 签名 + 错误码映射
- capabilities/endpoints/client —— L1 查询：资源与事件两类数据能力
- media —— L2 媒体：监控点抓拍落盘成会话产物（字节不进工具上下文）
- vision —— L3 视觉：对抓拍画面做 model_gateway.vision() 文字结论

本期纯调 API、不建库（与 mgmt 同型）；受 SECURITY_ENABLED 门控，默认关闭。
"""
