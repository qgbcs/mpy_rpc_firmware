# 兼容旧代码：from rpc import *
# 新代码请使用 import rpc
from rpc import *
import rpc as _rpc
import sys as _sys

# 让旧代码通过 mdot.ws_handler 赋值/读取仍作用于 rpc 模块
class _Alias:
    def __getattr__(self, name):
        return getattr(_rpc, name)
    def __setattr__(self, name, value):
        setattr(_rpc, name, value)

_sys.modules[__name__] = _Alias()
