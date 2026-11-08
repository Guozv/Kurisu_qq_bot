"""Allowlisted login diagnostics: never persist upstream text, tickets or credentials."""

import re

MESSAGES = {
    "campus_account_missing": "校园跑系统未找到对应账号或资料，请先确认官方校园跑 App 中的账号是否已开通。",
    "identifier_not_found": "学校未找到填写的人员编号或学号，请填写官方登录所用的完整账号，保留 U 等字母前缀。",
    "captcha_rejected": "学校未接受图片验证码，请重新开始登录，填写新图片中的验证码。",
    "dynamic_rejected": "学校未接受动态验证码，请重新登录并填写最新收到的动态码。",
    "credentials_rejected": "学校提示账号或密码不正确，请核对校园统一身份认证账号后重试。",
    "account_locked": "学校提示账号被锁定或尝试次数受限，请稍后再试或通过学校官方入口处理。",
    "access_denied": "学校接口暂时拒绝访问，请稍后重试；无需反复修改密码。",
    "network": "连接学校登录接口失败，请稍后重试。",
    "timeout": "本次登录等待超时，请重新开始并在三分钟内填写验证码。",
    "redirect_rejected": "学校登录跳转到了未获准的地址，已停止发送认证信息，请稍后重试。",
    "login_form_changed": "未能识别学校登录表单，需要检查接口兼容性。",
    "login_callback_missing": "学校未返回校园跑登录凭据，请重新登录；若持续出现，请反馈此错误码。",
    "token_format": "学校返回的登录凭据格式无法识别，请反馈此错误码。",
    "cas_rejected": "学校登录页未通过本次认证，请反馈错误码以继续检查。",
    "credential_save": "认证流程未能保存有效登录凭据，请重新登录；若持续出现，请反馈此错误码。",
    "internal": "校园登录服务处理异常，请稍后重试并反馈此错误码。",
}


def classify(error, source_host=""):
    text = str(error or "")
    if source_host == "petzjk.hust.edu.cn" and "不存在" in text:
        return "campus_account_missing"
    if "学号不存在" in text or "人员编号不存在" in text:
        return "identifier_not_found"
    if "Unexpected authentication destination" in text or "重定向目标异常" in text:
        return "redirect_rejected"
    if any(word in text for word in ("锁定", "冻结", "次数过多", "尝试次数")):
        return "account_locked"
    if "验证码" in text and any(word in text for word in ("错误", "不正确", "无效", "失效", "过期")):
        return (
            "dynamic_rejected"
            if any(word in text for word in ("动态", "短信", "企业微信"))
            else "captcha_rejected"
        )
    if any(
        word in text
        for word in (
            "密码错误",
            "密码不正确",
            "密码有误",
            "密码无效",
            "账号不存在",
            "用户不存在",
            "用户名不存在",
            "帐号不存在",
            "账户不存在",
            "不存在的用户",
            "不存在的帐号",
        )
    ):
        return "credentials_rejected"
    if re.search(r"HTTP (?:401|403)", text):
        return "access_denied"
    if any(word in text for word in ("无法打开", "提交失败", "下载失败", "网络请求失败")):
        return "network"
    if "loginForm" in text or "RSA" in text:
        return "login_form_changed"
    if "凭证格式" in text:
        return "token_format"
    if any(word in text for word in ("未返回登录凭证", "登录回调", "data 对象", "无效 JSON")):
        return "login_callback_missing"
    return "cas_rejected"


def school_message(error, private_values=()):
    text = str(error or "")[:2048]
    for value in sorted((str(v) for v in private_values if v), key=len, reverse=True):
        text = text.replace(value, "【已隐去】")
    text = re.sub(r"https?://[^\s]+", " ", text)
    # Keep only Chinese prose and punctuation. IDs, cookies, tickets, JWTs,
    # encrypted values and URLs are never retained, even if reflected by CAS.
    text = re.sub(r"[^\u4e00-\u9fff，。；：！？、（）“”「」【】\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()[:160]


def details(error, private_values=()):
    text = str(error or "")
    match = re.search(r"HTTP ([1-5][0-9]{2})\b", text)
    words = [
        word
        for word in (
            "密码",
            "验证码",
            "动态",
            "企业微信",
            "二次",
            "锁定",
            "不存在",
            "过期",
            "拒绝",
            "表单",
            "RSA",
            "回调",
        )
        if word in text
    ]
    result = {"hints": words, "school_message": school_message(text, private_values)}
    if match:
        result["http_status"] = int(match[1])
    return result
