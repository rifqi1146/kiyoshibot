from telegram.ext import CallbackQueryHandler, ChosenInlineResultHandler, InlineQueryHandler

from handlers.help import help_callback
from handlers.gsearch import gsearch_callback
from handlers.dl.router import dl_callback, dlask_callback, dlres_callback, dlengine_callback, tiktok_slideshow_callback
from handlers.dl.inline import inline_dl_callback, inline_dl_chosen, inline_dl_query
from handlers.asupan import asupan_callback
from handlers.helpowner import helpowner_callback
from handlers.payment.qris import qris_callback
from handlers.reminder import reminder_cancel_cb
from handlers.waifu import waifu_next_cb, waifu_pref_cb
from handlers.music import music_callback
from handlers.quiz import quiz_callback
from handlers.broadcast import broadcast_callback
from handlers.setting import setting_callback
from handlers.manga import manga_callback
from handlers.retrotubeexplorer import lendirqu_callback, becekku_callback
from handlers.nekopoi import nekopoi_callback
from handlers.punishworld import punish_callback
from handlers.cosxplay import cosxplay_callback
from handlers.simontok import simontok_callback
from handlers.drakor import drakorid_callback
from handlers.moviebox import moviebox_callback
from handlers.anichin import anichin_callback
from handlers.firmware import firmware_callback
from handlers.blacklist import blacklist_callback_gate
from handlers.welcome import verify_method_callback
from handlers.ai import aibill_callback, aiprice_callback
from handlers.vps import (
    account_callback,
    firewall_callback,
    grant_callback,
    vps_callback,
    vpsowner_callback,
)


def register_callbacks(app):
    app.add_handler(
        CallbackQueryHandler(blacklist_callback_gate, pattern=r".*"),
        group=-99,
    )
    app.add_handler(CallbackQueryHandler(help_callback, pattern=r"^help:"))
    app.add_handler(CallbackQueryHandler(gsearch_callback, pattern=r"^gsearch:"))
    app.add_handler(CallbackQueryHandler(dlask_callback, pattern=r"^dlask:"))
    app.add_handler(CallbackQueryHandler(dlres_callback, pattern=r"^dlres:"))
    app.add_handler(CallbackQueryHandler(tiktok_slideshow_callback, pattern=r"^ttslide:"))
    app.add_handler(CallbackQueryHandler(dl_callback, pattern=r"^dl:"))
    app.add_handler(CallbackQueryHandler(asupan_callback, pattern=r"^asupan:"))
    app.add_handler(CallbackQueryHandler(helpowner_callback, pattern=r"^helpowner:"))
    app.add_handler(CallbackQueryHandler(qris_callback, pattern=r"^qris:"))
    app.add_handler(CallbackQueryHandler(reminder_cancel_cb, pattern=r"^reminder:"))
    app.add_handler(CallbackQueryHandler(waifu_next_cb, pattern=r"^waifu:-?\d+:\d+:next$"))
    app.add_handler(CallbackQueryHandler(waifu_pref_cb, pattern=r"^waifu:-?\d+:\d+:pref$"))
    app.add_handler(CallbackQueryHandler(music_callback, pattern=r"^music_(download|page|cancel):"))
    app.add_handler(CallbackQueryHandler(quiz_callback, pattern=r"^quizans:"))
    app.add_handler(CallbackQueryHandler(broadcast_callback, pattern=r"^broadcast:"))
    app.add_handler(CallbackQueryHandler(setting_callback, pattern=r"^setting:"))
    app.add_handler(CallbackQueryHandler(manga_callback, pattern="^(mgdex:|mgmaid:|mgnh:|readmanga_|switchch_|nav_|detailmanga_|ignore|close_manga|nhdetail_|nhread_|nhnav_|maiddet_|maidread_|maidnav_|pdfdex_|pdfmaid_|pdfnh_)"))
    app.add_handler(CallbackQueryHandler(dlengine_callback, pattern=r"^dlengine:"))
    app.add_handler(CallbackQueryHandler(lendirqu_callback, pattern=r"^lq:"))
    app.add_handler(CallbackQueryHandler(becekku_callback, pattern=r"^bq:"))
    app.add_handler(CallbackQueryHandler(nekopoi_callback, pattern=r"^nk:"))
    app.add_handler(CallbackQueryHandler(punish_callback, pattern=r"^pw:"))
    app.add_handler(CallbackQueryHandler(cosxplay_callback, pattern=r"^cx:"))
    app.add_handler(CallbackQueryHandler(simontok_callback, pattern=r"^sm:"))
    app.add_handler(CallbackQueryHandler(drakorid_callback, pattern=r"^dk:"))
    app.add_handler(CallbackQueryHandler(moviebox_callback, pattern=r"^mb:"))
    app.add_handler(CallbackQueryHandler(anichin_callback, pattern=r"^ac:"))
    app.add_handler(CallbackQueryHandler(firmware_callback, pattern=r"^fw:"))
    app.add_handler(CallbackQueryHandler(verify_method_callback, pattern=r"^vmethod:"))
    app.add_handler(CallbackQueryHandler(aibill_callback, pattern=r"^aibill:"))
    app.add_handler(CallbackQueryHandler(aiprice_callback, pattern=r"^aiprice:"))
    app.add_handler(CallbackQueryHandler(vps_callback, pattern=r"^vps:"))
    app.add_handler(
        CallbackQueryHandler(
            grant_callback, pattern=r"^vpsown:(gtier|gdays|gregion|gos|ggo|ggrant|gcancel)"
        )
    )
    app.add_handler(
        CallbackQueryHandler(
            vpsowner_callback,
            pattern=r"^vpsown:(?!gtier:|gdays:|gregion:|gos:|ggo:|ggrant:|gcancel$)",
        )
    )
    app.add_handler(CallbackQueryHandler(account_callback, pattern=r"^vpsacc:"))
    app.add_handler(CallbackQueryHandler(firewall_callback, pattern=r"^fwr:"))
    app.add_handler(InlineQueryHandler(inline_dl_query))
    app.add_handler(ChosenInlineResultHandler(inline_dl_chosen))
    app.add_handler(CallbackQueryHandler(inline_dl_callback, pattern=r"^inldl:"))

    