class BaseMiddleware: pass
class Bot:
    def __init__(self,*a,**k): pass
class Dispatcher:
    def __init__(self,*a,**k): self.r=[]
    def include_router(self,r): self.r.append(r)
class _Flt:
    def __getattr__(self,n): return _Flt()
    def __call__(self,*a,**k): return _Flt()
    def startswith(self,*a): return _Flt()
    def __eq__(self,o): return _Flt()
    __hash__=object.__hash__
F=_Flt()
class _Obs:
    def middleware(self,m): pass
    def __call__(self,*a,**k): return lambda f: f
class Router:
    def __init__(self): self.message=_Obs(); self.callback_query=_Obs()
