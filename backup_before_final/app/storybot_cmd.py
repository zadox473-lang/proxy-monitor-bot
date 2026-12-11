from aiogram import Router, types
from aiogram.filters import Command

router = Router()

@router.message(Command("storybot"))
async def set_story_bot(message: types.Message, db, is_admin: bool):
    if not is_admin:
        return
    
    args = message.text.split()
    if len(args) < 2:
        await message.answer("Usage:\n/storybot @username (Set bot)\n/storybot test <url> (Test link)")
        return
        
    if args[1].lower() == "test":
        if len(args) < 3:
            await message.answer("Please provide a URL to test.")
            return
        url = args[2]
        await message.answer(f"Testing URL via story bot... ⏳")
        await message.answer("URL testing logic aapke userbot ke through trigger hogi (interval pe).")
        return

    bot_username = args[1].lstrip("@")
    await db.sset("story_bot", bot_username)
    await message.answer(f"✅ Story bot set to @{bot_username}. Ab monitor engine isi bot se check karega.")
