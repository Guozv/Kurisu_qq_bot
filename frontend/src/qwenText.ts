export const qwenTextNotice =
  '默认将已授权的普通文字原文发送给第三方 Qwen，可能包含昵称、QQ 号和联系方式。凭据另行遮盖。选择脱敏会尽量隐藏个人信息，仍可能漏识别。'
export const qwenTextMode = (redact?: boolean) => (redact ? '脱敏' : '原文')
