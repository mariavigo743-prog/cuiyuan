"""插件系统异常定义。"""


class PluginError(Exception):
    """插件系统基础异常。"""


class PluginNotFound(PluginError):
    """插件不存在。"""


class PluginAlreadyInstalled(PluginError):
    """插件已安装（同名）。"""


class PluginConflict(PluginError):
    """工具名被占用 / 含非法字符。"""


class PluginManifestError(PluginError):
    """plugin.yaml 缺失 / 非法 / 名校验失败。"""


class PluginUnsupportedSource(PluginError):
    """不支持的安装来源（scheme 不在白名单 / 类型无法识别）。"""
