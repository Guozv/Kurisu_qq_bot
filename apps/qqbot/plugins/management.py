from apps.qqbot.registry import BackgroundTaskSpec, PluginSpec
from packages.core.admin_management import process

PLUGIN=PluginSpec("management","网页管理任务",{},None,owner_only=True,private_only=True,
                  background_tasks=(BackgroundTaskSpec("operations",1,process,run_when_disabled=True),))
