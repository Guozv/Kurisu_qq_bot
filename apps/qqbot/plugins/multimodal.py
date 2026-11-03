from apps.qqbot.registry import PluginSpec


async def handle(ctx, command, argument):
    voice = ("语音：直接发送QQ语音，先识别内容再用文字回复；每次1条、最长2分钟。\n"
             if ctx.settings.speech_enabled else "语音：暂未启用，稍后部署。\n")
    return ("图片：直接发送截图或照片，可附带问题；每次最多4张、单张8MB。\n" + voice +
            "历史图片：可以继续问本会话前面的图片，或回复原图并提问；也支持合并转发聊天记录中的图片。\n"
            "原图按会话缓存，默认有效7天并跟随最近20轮记忆；/reset 会清空该会话图片。\n"
            "联网：发送 /search 关键词，或明确说“帮我联网查一下……”。\n"
            "群里使用时，需要 @机器人或回复机器人消息。")


PLUGIN = PluginSpec("multimodal", "图片与语音聊天", {"media": "查看图片、语音和联网聊天用法"}, handle,
                    config_keys=("VISION_ENABLED", "SPEECH_ENABLED", "MEDIA_MAX_IMAGES"))
