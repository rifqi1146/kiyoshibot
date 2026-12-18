from .commands import make_site_cmd
from .callbacks import lendirqu_callback

lendirqu_cmd = make_site_cmd("lendirqu")

__all__ = ["lendirqu_cmd", "lendirqu_callback"]
