from javascript import require, On
import time, threading, math, json, os, random
mineflayer = require('mineflayer')
pathfinder = require('mineflayer-pathfinder')
Vec3 = require('vec3')

# ============ ГОЛОС ============
try:
    import speech_recognition as sr
    VOICE_AVAILABLE = True
except Exception as e:
    VOICE_AVAILABLE = False
    print(f"⚠️ Голос отключён: {e}")

WAKE_WORD = ""
VOICE_LANG = "ru-RU"

# ============ КОНСТАНТЫ ============
BOT_NAME = "Autonaut"
HOST = "localhost"
PORT = 25565
BASES_FILE = "bases.json"
print(f"🛰️ Подключение к {HOST}:{PORT}")

bases = {}
last_health = 20
busy_action = None
cancel_flag = False
_busy_lock = threading.Lock()
_last_chat = ("", 0.0)
mcData = None
movements_normal = None
movements_mining = None
bot = None
reconnect_attempts = 0
MAX_RECONNECTS = 20
recent_doors = {}
broken_doors = {}
MASTER = None

# ============ УТИЛИТЫ ============
def _extract_event_args(*args):
    if args:
        first = args[0]
        try:
            if hasattr(first, 'chat') and hasattr(first, 'username') and hasattr(first, 'entity'):
                return first, args[1:]
        except Exception:
            pass
    return None, args

def _get_player_names():
    """Список ников игроков. bot.players — JS-объект, у него нет .keys()/.items()."""
    if not bot:
        return []
    players = getattr(bot, 'players', None)
    if players is None:
        return []
    try:
        return [str(n) for n in players]
    except Exception:
        pass
    try:
        return [str(n) for n in list(players)]
    except Exception:
        pass
    try:
        k = getattr(players, 'keys', None)
        if callable(k):
            return [str(n) for n in k()]
    except Exception:
        pass
    return []

def _has_player(name):
    if not name:
        return False
    try:
        return name in _get_player_names()
    except Exception:
        return False

def say(msg, dedup=1.0):
    global _last_chat
    now = time.time()
    if msg == _last_chat[0] and (now - _last_chat[1]) < dedup: return
    _last_chat = (msg, now)
    try: bot.chat(msg)
    except: pass

def clean_name(name):
    name = name.lower().strip()
    if ':' in name: name = name.split(':')[-1]
    return name

def safe_dist(p1, p2):
    try: return p1.distanceTo(p2) if p1 and p2 else 999.0
    except: return 999.0

def check_cancel(): return cancel_flag

def get_master():
    global MASTER
    if not bot or not getattr(bot, 'entity', None):
        return None
    names = _get_player_names()
    if not names:
        return None
    try:
        if MASTER and MASTER in names:
            p = bot.players[MASTER]
            if p and getattr(p, 'entity', None):
                return MASTER
        bot_pos = bot.entity.position
        nearest, best = None, 999.0
        for name in names:
            if name == BOT_NAME:
                continue
            try:
                p = bot.players[name]
            except Exception:
                continue
            if not p:
                continue
            ent = getattr(p, 'entity', None)
            if not ent:
                continue
            try:
                d = safe_dist(bot_pos, ent.position)
            except Exception:
                continue
            if d < best:
                best, nearest = d, name
        return nearest
    except Exception as e:
        print(f"get_master: {e}")
        return None

def guarded(name):
    def deco(fn):
        def wrapper(*a, **kw):
            global busy_action, cancel_flag
            with _busy_lock:
                if busy_action is not None:
                    say(f"⏳ Занят: '{busy_action}'. !stop для отмены.")
                    return
                busy_action = name
                cancel_flag = False
            try: return fn(*a, **kw)
            except Exception as e: print(f"❌ [{name}] {e}")
            finally:
                with _busy_lock: busy_action = None
                try: bot.pathfinder.setGoal(None)
                except: pass
        return wrapper
    return deco

def force_reset():
    global cancel_flag, busy_action, recent_doors
    cancel_flag = True
    recent_doors.clear()
    with _busy_lock: busy_action = None
    try:
        if bot and bot.pathfinder:
            bot.pathfinder.setGoal(None)
            try: bot.pathfinder.stop()
            except: pass
        if bot:
            bot.clearControlStates()
            if bot.currentWindow: bot.closeWindow(bot.currentWindow)
            for st in ('forward', 'back', 'left', 'right', 'jump', 'sprint', 'sneak'):
                try: bot.setControlState(st, False)
                except: pass
    except: pass

# ============ ЧАТ ============
CHAT_RESPONSES = {
    "дарова": "Дарова, бро! 🗿", "привет": "Привет! 🤖", "ку": "Ку! 💬", "здарова": "Здарова! 🔥",
    "хай": "Хай! ✌️", "как дела": "Норм, копаю. А у тебя? ⛏️", "как ты": "Всё отлично, если не застрял в двери! 🚪",
    "что делаешь": "Да вот, {action}...", "чем занят": "Да вот, {action}...", "спасибо": "Всегда пожалуйста! 🤝",
    "пока": "Пока, бро! 🗿", "молодец": "Стараюсь! 🫡", "ты кто": "Я Автонавт! 🤖", "да": "Ага! 👍",
    "нет": "Ладно... 👎", "ок": "Ок! 👌", "что умеешь": "Много чего! Напиши !help. 📋"
}

def get_chat_response(msg):
    mc = msg.lower().strip('!?., ')
    if mc in CHAT_RESPONSES:
        r = CHAT_RESPONSES[mc]
        if '{action}' in r: return r.format(action=busy_action if busy_action else "отдыхаю")
        return r
    if mc.startswith("бот "):
        s = mc[4:].strip()
        if s in CHAT_RESPONSES: return CHAT_RESPONSES[s]
    for w, r in CHAT_RESPONSES.items():
        if w in mc and len(w) > 3: return r
    return None

HELP_GROUPS = {
    "move": {"emoji": "🚶", "title": "ДВИЖЕНИЕ", "commands": {"!goto <x> <y> <z>": "идти", "!come": "подойти", "!follow": "следовать", "!guard": "охранять", "!stop": "сброс", "!tp": "телепорт"}},
    "fight": {"emoji": "⚔️", "title": "БОЙ", "commands": {"!attack": "атаковать", "!shoot": "стрелять", "!meat <n>": "охота", "!armor": "броня", "!eat": "поесть"}},
    "farm": {"emoji": "🌾", "title": "ФЕРМА", "commands": {"!tree": "рубить", "!mine <блок>": "копать", "!harvest": "урожай", "!plow <1/3>": "вспахать", "!plant <семя>": "посадить", "!pickup": "подобрать"}},
    "dig": {"emoji": "⛏️", "title": "ШАХТА", "commands": {"!shahta": "копать вниз", "!shahtastr": "копать лестницу"}},
    "base": {"emoji": "🏠", "title": "БАЗЫ", "commands": {"!setbase <n>": "база", "!gotobase <n>": "идти на базу", "!bases": "список", "!sleep": "спать", "!storage <пр> <n>": "сундук"}},
    "build": {"emoji": "🏗️", "title": "ПОСТРОЙКИ", "commands": {"!build <имя>": "3 блока вперёд", "!build <имя> <x> <y> <z>": "на координатах", "!buildlist": "список", "!autobuild <имя>": "алиас"}},
    "util": {"emoji": "🛠️", "title": "УТИЛИТЫ", "commands": {"!craft <пр>": "крафт", "!inventory": "инв", "!equip <пр>": "в руку", "!pillar": "столб", "!dropall": "мусор", "!status": "статус", "!where": "координаты", "!master <ник>": "мастер"}},
    "loop": {"emoji": "🔄", "title": "ЦИКЛЫ", "commands": {"!loop <n> <действие>": "цикл"}},
}

def show_help(group=None):
    if group:
        g = HELP_GROUPS.get(group.lower().strip())
        if not g: return say(f"❓ Нет группы '{group}'.")
        info = g
        lines = [f"{info['emoji']} {info['title']}:"] + [f"  {cmd} — {desc}" for cmd, desc in info["commands"].items()]
    else:
        lines = ["📋 КОМАНДЫ:"] + [f"  {info['emoji']} !help {key} — {info['title']}" for key, info in HELP_GROUPS.items()] + ["🚨 !stop | 🪄 !tp"]
    for line in lines: say(line); time.sleep(0.3)

def load_bases():
    global bases
    if os.path.exists(BASES_FILE):
        try:
            with open(BASES_FILE, "r", encoding="utf-8") as f: bases = json.load(f)
        except: bases = {}

def save_bases():
    try:
        with open(BASES_FILE, "w", encoding="utf-8") as f: json.dump(bases, f, indent=4)
    except: pass
load_bases()

# ============ ДВЕРИ ============
def destroy_door(block):
    if not block or not bot: return False
    try:
        if 'half' in block.getProperties() and block.getProperties()['half'] == 'upper':
            block = bot.blockAt(block.position.offset(0, -1, 0)) or block
        say(f"💥 ЛОМАЮ {block.name}!")
        tool = next((i for i in bot.inventory.items() if '_axe' in i.name or '_pickaxe' in i.name), None)
        if tool:
            try: bot.equip(tool, 'hand')
            except: pass
        bot.lookAt(block.position.offset(0.5, 0.5, 0.5))
        bot.dig(block, True); time.sleep(1)
        _do_pickup(max_dist=4.0, silent=True)
        bot.setControlState('forward', True); bot.setControlState('jump', True)
        time.sleep(0.5)
        bot.setControlState('jump', False); bot.setControlState('forward', False)
        return True
    except: return False

def restore_broken_doors():
    global broken_doors
    if not broken_doors or not bot: return
    for pos, dn in list(broken_doors.items()):
        tp = Vec3(pos[0], pos[1], pos[2])
        if safe_dist(bot.entity.position, tp) < 3.5: continue
        item = next((i for i in bot.inventory.items() if i.name == dn), None)
        if item:
            try:
                if bot.blockAt(tp).name != 'air': del broken_doors[pos]; continue
                bot.equip(item, 'hand'); time.sleep(0.2)
                ref = bot.blockAt(tp.offset(0, -1, 0))
                if ref and ref.name != 'air':
                    bot.placeBlock(ref, Vec3(0, 1, 0)); del broken_doors[pos]; time.sleep(0.3)
            except: pass
        else: del broken_doors[pos]

def brute_force_move(x, y, z):
    if not bot or not bot.entity: return False
    target = Vec3(float(x), float(y), float(z))
    try:
        bot.pathfinder.setGoal(None); bot.setControlState('sprint', True)
        t0 = time.time(); lp = bot.entity.position.clone()
        while time.time() - t0 < 5.0:
            if check_cancel() or not bot.entity or safe_dist(bot.entity.position, target) <= 1.5: break
            bot.lookAt(Vec3(target.x, bot.entity.position.y + 1.6, target.z))
            bot.setControlState('forward', True); time.sleep(0.2)
            if bot.entity.position.distanceTo(lp) < 0.1:
                dp = bot.findBlock({'matching': _door_ids(), 'maxDistance': 2})
                if dp and not _is_iron_door(bot.blockAt(dp)): destroy_door(bot.blockAt(dp))
                else:
                    bot.setControlState('jump', True); time.sleep(0.15); bot.setControlState('jump', False)
            lp = bot.entity.position.clone()
    finally:
        if bot:
            for s in ('forward', 'jump', 'sprint'):
                bot.setControlState(s, False)
    restore_broken_doors()
    return safe_dist(bot.entity.position, target) <= 1.5

def dig_out_of_wall():
    if not bot or not bot.entity: return False
    bh = bot.blockAt(bot.entity.position.floored().offset(0, 1, 0))
    if bh and bh.name not in ['air', 'water']:
        try: bot.dig(bh, True); return True
        except: pass
    return False

def _door_ids():
    return [b.id for b in bot.registry.blocksArray if 'door' in b.name or 'gate' in b.name or 'trapdoor' in b.name] if bot else []

def _is_iron_door(block): return block and ('iron' in block.name.lower())

def _try_activate(block):
    if not block: return False
    try:
        if safe_dist(bot.entity.position, block.position.offset(0.5, 0.5, 0.5)) > 3.0:
            bot.pathfinder.setMovements(movements_normal)
            bot.pathfinder.setGoal(pathfinder.goals.GoalNear(block.position.x, block.position.y, block.position.z, 1))
            time.sleep(1); bot.pathfinder.setGoal(None)
        bot.lookAt(block.position.offset(0.5, 0.5, 0.5)); time.sleep(0.05); bot.activateBlock(block)
        return True
    except: return False

def open_nearby_doors():
    if not bot or bot.health is None: return 0
    opened = 0; seen = set(); now = time.time()
    for k in list(recent_doors.keys()):
        if now - recent_doors[k] > 10.0: del recent_doors[k]
    for pos in bot.findBlocks({'matching': _door_ids(), 'maxDistance': 5, 'count': 10}):
        if check_cancel() or opened >= 1: break
        key = (pos.x, pos.y, pos.z)
        if key in seen or key in recent_doors: continue
        seen.add(key)
        block = bot.blockAt(pos)
        if not block or _is_iron_door(block): continue
        try: props = block.getProperties()
        except: continue
        if not props or 'open' not in props or props['open']: continue
        if 'half' in props and props['half'] == 'upper':
            lower = bot.blockAt(pos.offset(0, -1, 0))
            if lower and 'half' in lower.getProperties() and lower.getProperties()['half'] == 'lower': block = lower
        if _try_activate(block):
            opened += 1; recent_doors[key] = now; time.sleep(0.4)
    return opened

def close_open_doors():
    if not bot or bot.health is None or bot.health <= 0: return
    for pos in bot.findBlocks({'matching': _door_ids(), 'maxDistance': 4, 'count': 5}):
        block = bot.blockAt(pos)
        if not block or _is_iron_door(block): continue
        try: props = block.getProperties()
        except: continue
        if props and 'open' in props and props['open'] and safe_dist(bot.entity.position, block.position.offset(0.5, 0.5, 0.5)) > 1.5:
            if 'half' in props and props['half'] == 'upper': block = bot.blockAt(pos.offset(0, -1, 0)) or block
            try: bot.lookAt(block.position.offset(0.5, 0.5, 0.5)); bot.activateBlock(block); time.sleep(0.2)
            except: pass

def unstick_bot():
    if not bot or dig_out_of_wall(): return
    try:
        doors = bot.findBlocks({'matching': _door_ids(), 'maxDistance': 2, 'count': 3})
        if doors and not _is_iron_door(bot.blockAt(doors[0])): destroy_door(bot.blockAt(doors[0])); return
        bot.setControlState('back', True); time.sleep(0.5); bot.setControlState('back', False)
    except: pass

def walk_until(x, y, z, timeout=30.0, tolerance=1.5):
    if not bot or not movements_normal or not bot.pathfinder or bot.health is None or bot.health <= 0: return False
    target = Vec3(float(x), float(y), float(z))
    if safe_dist(bot.entity.position, target) <= 4.0: return brute_force_move(x, y, z)
    bot.pathfinder.setMovements(movements_normal)
    try: bot.pathfinder.setGoal(pathfinder.goals.GoalNear(int(target.x), int(target.y), int(target.z), 1))
    except: return False
    t0 = time.time(); lp = bot.entity.position.clone(); st = 0.0; dc = 0.0
    while time.time() - t0 < timeout:
        if check_cancel() or not bot or bot.health is None or bot.health <= 0: break
        if safe_dist(bot.entity.position, target) <= tolerance: break
        if safe_dist(bot.entity.position, target) <= 4.0: brute_force_move(x, y, z); break
        if bot.pathfinder.isMoving() and safe_dist(lp, bot.entity.position) < 0.05:
            st += 0.3
            if st >= 1.0:
                unstick_bot(); st = 0.0; time.sleep(0.5)
                try: bot.pathfinder.setGoal(pathfinder.goals.GoalNear(int(target.x), int(target.y), int(target.z), 1))
                except: pass
        else: st = 0.0
        if time.time() - dc > 2.0: open_nearby_doors(); dc = time.time()
        lp = bot.entity.position.clone(); time.sleep(0.3)
    try: bot.pathfinder.setGoal(None)
    except: pass
    restore_broken_doors()
    return safe_dist(bot.entity.position, target) <= tolerance + 1.0

def _get_best_pickaxe():
    if not bot: return None
    tiers = {'netherite': 6, 'diamond': 5, 'iron': 4, 'stone': 3, 'golden': 2, 'wooden': 1}
    best, bt = None, 0
    for it in bot.inventory.items():
        if '_pickaxe' in it.name:
            t = next((v for k, v in tiers.items() if k in it.name), 0)
            if t > bt: bt, best = t, it
    return best

# ============ ДЕЙСТВИЯ ============
@guarded("shahta")
def action_shahta(username):
    if not bot: return
    say("⛏️ Копаю вниз...")
    pick = _get_best_pickaxe()
    if not pick: return say("❌ Нет кирки!")
    try: bot.equip(pick, 'hand')
    except: pass
    mined = 0
    while not check_cancel() and bot.health > 0:
        pos = bot.entity.position
        b1 = bot.blockAt(pos.offset(0, -1, 0))
        b2 = bot.blockAt(pos.offset(0, -2, 0))
        if not b1 or b1.name in ['air', 'water', 'bedrock']: break
        if b2 and b2.name in ['lava', 'flowing_lava', 'water', 'flowing_water']:
            say("🌋 Лава ниже! Останавливаюсь."); break
        say(f"⛏️ {b1.name}...", dedup=2.0)
        try: bot.dig(b1); mined += 1; time.sleep(0.2)
        except: pass
        if mined % 3 == 0:
            try: _do_pickup(max_dist=4.0, silent=True)
            except: pass
    try: _do_pickup(max_dist=5.0, silent=True)
    except: pass
    say(f"✅ Шахта окончена: {mined}")

@guarded("shahtastr")
def action_shahtastr(username):
    if not bot: return
    say("🪜 Копаю лестницу...")
    if _has_player(username):
        try:
            p = bot.players[username]
            if p and getattr(p, 'entity', None):
                bot.lookAt(p.entity.position.offset(0, 1.6, 0))
        except: pass
    pick = _get_best_pickaxe()
    if not pick: return say("❌ Нет кирки!")
    try: bot.equip(pick, 'hand')
    except: pass
    mined = 0
    for _ in range(50):
        if check_cancel() or bot.health <= 0: break
        yaw = bot.entity.yaw
        dx, dz = int(round(-math.sin(yaw))), int(round(-math.cos(yaw)))
        bd = bot.blockAt(bot.entity.position.offset(0, -1, 0))
        bb = bot.blockAt(bot.entity.position.offset(0, -2, 0))
        if bb and bb.name in ['lava', 'flowing_lava']: say("🌋 Лава!"); break
        if bd and bd.name not in ['air', 'bedrock', 'water', 'lava']:
            bot.dig(bd); mined += 1; time.sleep(0.2)
        bot.setControlState('sneak', True); time.sleep(0.3); bot.setControlState('sneak', False)
        for i in range(3):
            if check_cancel(): break
            for yo in [0, 1]:
                b = bot.blockAt(bot.entity.position.offset(dx, yo, dz))
                if b and b.name not in ['air', 'bedrock', 'water', 'lava']:
                    bot.lookAt(b.position.offset(0.5, 0.5, 0.5)); bot.dig(b); mined += 1; time.sleep(0.2)
            bot.setControlState('forward', True); time.sleep(0.4); bot.setControlState('forward', False); time.sleep(0.1)
            if bot.blockAt(bot.entity.position.offset(dx, 0, dz)).name == 'bedrock': return say("🛑 Бедрок!")
        if mined % 5 == 0:
            try: _do_pickup(max_dist=4.0, silent=True)
            except: pass
    try: _do_pickup(max_dist=5.0, silent=True)
    except: pass
    say(f"✅ Туннель: {mined}")

@guarded("mine")
def action_mine(block_name):
    if not bot or not movements_mining: return
    pick = _get_best_pickaxe()
    if pick:
        try: bot.equip(pick, 'hand')
        except: pass
    sn = clean_name(block_name)
    if sn in ["diamond", "coal", "iron", "gold", "copper", "emerald", "redstone", "lapis"]: sn += "_ore"
    ids = [b.id for b in bot.registry.blocksArray if sn in b.name]
    if not ids: return say(f"❌ Не знаю блок '{block_name}'!")
    mined = 0; say(f"🔍 Ищу {sn}..."); bot.pathfinder.setMovements(movements_mining)
    try:
        while not check_cancel():
            if bot.health is None or bot.health <= 0: break
            block = bot.findBlock({'matching': ids, 'maxDistance': 64})
            if not block: say(f"📦 Больше нет {sn}! (Добыто: {mined})"); break
            if "grass" not in block.name and "flower" not in block.name: say(f"⛏️ Нашёл {block.name}!", dedup=2.0)
            bot.pathfinder.setGoal(pathfinder.goals.GoalNear(block.position.x, block.position.y, block.position.z, 2))
            ok = False
            for _ in range(20):
                if check_cancel() or bot.health is None or bot.health <= 0: break
                if safe_dist(bot.entity.position, block.position) <= 4.0: ok = True; break
                time.sleep(0.5)
            if ok:
                bot.pathfinder.setGoal(None); time.sleep(0.3); bot.lookAt(block.position.offset(0.5, 0.5, 0.5))
                try: bot.dig(block); mined += 1; time.sleep(0.2)
                except: pass
                try: _do_pickup(max_dist=5.0, silent=True)
                except: pass
            else: say("❌ Застрял."); break
    finally:
        try: bot.pathfinder.setGoal(None); bot.pathfinder.setMovements(movements_normal)
        except: pass
    if mined > 0: say(f"✅ Добыто: {mined}")

def action_status():
    if not bot or bot.health is None: return
    pos = bot.entity.position if bot.entity else None
    ac = sum(1 for i in bot.inventory.items() if any(p in i.name for p in ('helmet','chestplate','leggings','boots')))
    say(f"❤️ {int(bot.health/2)}/10 | 🍗 {int(bot.food/2)}/10 | 🛡️ {ac}/4 | 📍 {f'({int(pos.x)},{int(pos.y)},{int(pos.z)})' if pos else '?'}")

def action_where():
    if bot and bot.entity and bot.entity.position:
        p = bot.entity.position; say(f"📍 ({int(p.x)}, {int(p.y)}, {int(p.z)})")

def get_closest_hostile():
    if not bot or bot.health is None or not bot.entity: return None
    hostiles = ['zombie', 'husk', 'drowned', 'skeleton', 'stray', 'creeper', 'spider', 'cave_spider', 'witch', 'enderman', 'slime', 'magma_cube', 'pillager', 'vindicator']
    target, md = None, 15.0
    for eid in bot.entities:
        e = bot.entities[eid]
        if not e or not hasattr(e, 'position') or not e.position or e.type == 'player' or e.username == BOT_NAME: continue
        if hasattr(e, 'name') and e.name in hostiles:
            d = safe_dist(bot.entity.position, e.position)
            if d < md: md, target = d, e
    return target

@guarded("goto")
def action_goto(x, y, z):
    try: ix, iy, iz = int(float(x)), int(float(y)), int(float(z))
    except: return say("❌ Ошибка координат!")
    say(f"🏃 Иду на ({ix}, {iy}, {iz})...")
    if walk_until(ix, iy, iz, timeout=45.0): say("✅ Пришёл!")
    else: say("❌ Не смог дойти")

@guarded("follow")
def action_follow_loop(username):
    if not bot or not movements_normal or not bot.pathfinder: return
    if not _has_player(username):
        return say(f"👀 Игрок {username} не в сети.")
    say(f"🏃 Следую за {username}")
    bot.pathfinder.setMovements(movements_normal)
    lp = bot.entity.position.clone(); stuck = 0
    while not check_cancel():
        if not bot or bot.health is None or bot.health <= 0 or not bot.entity: break
        if bot.pathfinder.isMoving() and safe_dist(lp, bot.entity.position) < 0.1:
            stuck += 0.5
            if stuck > 0.5:
                try:
                    p = bot.players[username]
                    if p and getattr(p, 'entity', None) and p.entity.position:
                        brute_force_move(p.entity.position.x, p.entity.position.y, p.entity.position.z)
                except: pass
                stuck = 0
        else: stuck = 0
        lp = bot.entity.position.clone()
        if _has_player(username):
            try:
                p = bot.players[username]
                if p and getattr(p, 'entity', None) and p.entity.position:
                    if safe_dist(bot.entity.position, p.entity.position) > 2.0:
                        try: bot.pathfinder.setGoal(pathfinder.goals.GoalFollow(p.entity, 2), True)
                        except: pass
                    elif bot.pathfinder.isMoving(): bot.pathfinder.setGoal(None); close_open_doors()
            except: pass
        time.sleep(0.5)
    try: bot.pathfinder.setGoal(None)
    except: pass
    say("🛑 Стоп.")

@guarded("guard")
def action_guard_follow(username):
    if not bot or not movements_normal or not bot.pathfinder: return
    if not _has_player(username):
        return say(f"👀 Игрок {username} не в сети.")
    say(f"🛡️ Охраняю {username}")
    bot.pathfinder.setMovements(movements_normal)
    lp = bot.entity.position.clone(); stuck = 0
    while not check_cancel():
        if not bot or bot.health is None or bot.health <= 0 or not bot.entity: break
        if bot.pathfinder.isMoving() and safe_dist(lp, bot.entity.position) < 0.1:
            stuck += 0.5
            if stuck > 0.5: unstick_bot(); stuck = 0
        else: stuck = 0
        lp = bot.entity.position.clone()
        target = get_closest_hostile()
        if target:
            say(f"⚔️ Атакую {target.name}!")
            try:
                tid = target.id; bot.pathfinder.setGoal(pathfinder.goals.GoalFollow(target, 1), True); time.sleep(1.0)
                for _ in range(5):
                    if check_cancel() or tid not in bot.entities: break
                    t = bot.entities[tid]
                    if t and t.position and safe_dist(bot.entity.position, t.position) <= 3.5:
                        bot.lookAt(t.position.offset(0, 1, 0)); bot.attack(t); time.sleep(0.6)
                    else: bot.pathfinder.setGoal(pathfinder.goals.GoalFollow(t, 1), True); time.sleep(0.5)
            except: pass
        else:
            if _has_player(username):
                try:
                    p = bot.players[username]
                    if p and getattr(p, 'entity', None) and p.entity.position and safe_dist(bot.entity.position, p.entity.position) > 2.0:
                        try: bot.pathfinder.setGoal(pathfinder.goals.GoalFollow(p.entity, 2), True)
                        except: pass
                    elif bot.pathfinder.isMoving(): bot.pathfinder.setGoal(None); close_open_doors()
                except: pass
        time.sleep(0.5)
    try: bot.pathfinder.setGoal(None)
    except: pass
    say("🛑 Стоп.")

@guarded("come")
def action_come(username):
    if not bot or not getattr(bot, 'entity', None):
        return
    if not _has_player(username):
        return say("👀 Не вижу тебя.")
    try:
        p = bot.players[username]
    except Exception:
        return say("👀 Не вижу тебя.")
    if not p or not getattr(p, 'entity', None):
        return say("👀 Не вижу тебя.")
    say(f"🏃 Иду к тебе, {username}!")
    for _ in range(40):
        if check_cancel() or not bot or not bot.entity: break
        if p.entity and p.entity.position:
            if safe_dist(bot.entity.position, p.entity.position) <= 1.5:
                say("✅ Пришёл!"); break
            if safe_dist(bot.entity.position, p.entity.position) <= 4.0:
                brute_force_move(p.entity.position.x, p.entity.position.y, p.entity.position.z)
            else:
                walk_until(p.entity.position.x, p.entity.position.y, p.entity.position.z,
                           timeout=2.0, tolerance=1.5)
        time.sleep(0.2)
    close_open_doors()

@guarded("sleep")
def action_sleep():
    if not bot or bot.health is None or bot.health <= 0 or not bot.entity: return
    say("🛏️ Ищу кровать...")
    if 0 < bot.time.timeOfDay < 12500: return say("☀️ День, не хочу спать.")
    beds = [b.id for b in bot.registry.blocksArray if '_bed' in b.name]
    if not beds: return say("❌ Кроватей нет.")
    bed = bot.findBlock({'matching': beds, 'maxDistance': 32})
    if not bed: return say("❌ Нет кроватей рядом.")
    if not walk_until(bed.position.x, bed.position.y, bed.position.z, timeout=30): return say("❌ Не дошёл.")
    try: bot.lookAt(bed.position.offset(0.5, 0.5, 0.5)); time.sleep(0.5); bot.sleep(bed); say("💤 Zzz...")
    except Exception as e:
        err = str(e).lower(); say("👹 Монстры!" if "monsters" in err else "🚫 Занято!" if "occupied" in err else "❌ Ошибка сна.")

@guarded("setbase")
def action_setbase(num, username):
    if bot and _has_player(username):
        try:
            p = bot.players[username]
            if p and getattr(p, 'entity', None):
                pos = p.entity.position
                bases[str(num)] = (int(pos.x), int(pos.y), int(pos.z)); save_bases()
                say(f"🏠 База {num} на ({int(pos.x)},{int(pos.y)},{int(pos.z)})")
                return
        except: pass
    say("👀 Не вижу тебя.")

@guarded("gotobase")
def action_gotobase(num):
    if str(num) not in bases: return say(f"❌ Нет базы {num}!")
    x, y, z = bases[str(num)]; say(f"🏃 Иду на базу {num}")
    if walk_until(x, y, z, timeout=45): say("✅ На базе!")
    else: say("❌ Не дошёл")

@guarded("bases")
def action_listbases():
    if not bases: return say("📭 Нет баз.")
    say("🏠 " + ", ".join([f"№{k}({v[0]},{v[1]},{v[2]})" for k, v in bases.items()])[:250])

def _do_attack(silent=False):
    if not bot or bot.health is None or bot.health <= 0 or not movements_normal: return
    target = get_closest_hostile()
    if target:
        if not silent: say(f"⚔️ Атакую {target.name}!")
        try:
            tid = target.id; bot.pathfinder.setGoal(pathfinder.goals.GoalFollow(target, 1), True); time.sleep(1.5)
            for _ in range(5):
                if check_cancel() or tid not in bot.entities: break
                t = bot.entities[tid]
                if t and t.position and safe_dist(bot.entity.position, t.position) <= 3.5:
                    bot.lookAt(t.position.offset(0, 1, 0)); bot.attack(t); time.sleep(0.6)
                else: bot.pathfinder.setGoal(pathfinder.goals.GoalFollow(t, 1), True); time.sleep(0.5)
            bot.pathfinder.setGoal(None)
        except: pass
    elif not silent: say("🛡️ Врагов нет!")
action_attack = guarded("attack")(_do_attack)

@guarded("eat")
def action_eat():
    if not bot or bot.health is None or bot.health <= 0: return
    f = next((i for i in bot.inventory.items() if i.name in ['cooked_beef', 'cooked_porkchop', 'bread', 'apple', 'golden_apple']), None)
    if f:
        try: bot.equip(f, 'hand'); time.sleep(0.5); bot.consume(); say(f"🍖 Съел {f.name}!")
        except: say("❌ Не смог поесть.")
    else: say("🍽️ Нет еды!")

@guarded("inventory")
def action_inventory():
    if not bot: return
    items = bot.inventory.items()
    if not items: return say("🎒 Пусто!")
    say("🎒 " + ", ".join(f"{i.name} x{i.count}" for i in items)[:250])

@guarded("equip")
def action_equip_specific(name):
    if not bot: return
    n = clean_name(name)
    for item in bot.inventory.items():
        if n in item.name.lower():
            try: bot.equip(item, 'hand'); return say(f"🤚 Взял {item.name}!")
            except: pass
    say(f"❌ Нет '{n}'!")

@guarded("armor")
def action_equip_best_armor():
    if not bot or bot.health is None or bot.health <= 0: return
    tiers = {'netherite': 6, 'diamond': 5, 'iron': 4, 'chainmail': 3, 'golden': 2, 'leather': 1}
    best = {'helmet': None, 'chestplate': None, 'leggings': None, 'boots': None}
    bt = {'helmet': 0, 'chestplate': 0, 'leggings': 0, 'boots': 0}
    for it in bot.inventory.items():
        for piece in best:
            if piece in it.name:
                t = next((v for k, v in tiers.items() if k in it.name), 0)
                if t > bt[piece]: bt[piece], best[piece] = t, it
    eq = False
    for piece, it in best.items():
        if it:
            try: bot.equip(it, piece); eq = True
            except: pass
    say("🛡️ Броня надета!" if eq else "❌ Нет брони!")

def _do_dropall():
    if not bot or bot.health is None or bot.health <= 0: return 0
    keep = ['helmet', 'chestplate', 'leggings', 'boots', 'shield', 'sword', 'pickaxe', 'axe', 'bow', 'crossbow', 'arrow', 'door']
    d = 0
    for it in list(bot.inventory.items()):
        if not any(x in it.name for x in keep):
            try: bot.tossStack(it); d += 1
            except: pass
    return d

@guarded("dropall")
def action_dropall(): say(f"🗑️ Выбросил {_do_dropall()} стаков!")

@guarded("storage")
def action_storage(item_name, count):
    if not bot or bot.health is None or bot.health <= 0: return
    n, c = clean_name(item_name), int(count)
    chests = [bot.registry.blocksByName['chest'].id] + ([bot.registry.blocksByName['trapped_chest'].id] if 'trapped_chest' in bot.registry.blocksByName else [])
    chest = bot.findBlock({'matching': chests, 'maxDistance': 32})
    if not chest: return say("📦 Нет сундука!")
    if not walk_until(chest.position.x, chest.position.y, chest.position.z, timeout=30, tolerance=2.5): return say("❌ Не дошёл.")
    try:
        bot.lookAt(chest.position.offset(0.5, 0.5, 0.5)); time.sleep(0.5)
        cont = bot.openContainer(chest); time.sleep(1)
        if not cont: return say("❌ Не открылся!")
        item = next((i for i in bot.inventory.items() if n in i.name.lower()), None)
        if item: cont.deposit(item.type, None, c); say(f"📥 Положил {c} {n}!")
        else: say(f"❌ Нет '{n}'!")
    except: pass
    finally:
        try:
            if bot.currentWindow: bot.closeWindow(bot.currentWindow)
        except: pass
        close_open_doors()

def _do_tree():
    if not bot or bot.health is None or bot.health <= 0 or not bot.entity: return
    best, bt = None, 0
    for it in bot.inventory.items():
        if '_axe' in it.name:
            t = next((v for k, v in {'netherite':6,'diamond':5,'iron':4,'stone':3,'golden':2,'wooden':1}.items() if k in it.name), 0)
            if t > bt: bt, best = t, it
    if best:
        try: bot.equip(best, 'hand'); say(f"🪓 Взял {best.name}!")
        except: pass
    block = bot.findBlock({'matching': [b.id for b in bot.registry.blocksArray if 'log' in b.name], 'maxDistance': 32})
    if not block: return say("🌲 Деревьев нет :(")
    if not walk_until(block.position.x, block.position.y, block.position.z, timeout=30, tolerance=3.0): return say("❌ Не дошёл.")
    try:
        base_pos = block.position.floored()
        for y in range(base_pos.y, base_pos.y + 10):
            if check_cancel() or bot.health is None or bot.health <= 0: return
            tb = bot.blockAt(Vec3(base_pos.x, y, base_pos.z))
            if tb and tb.name != 'air' and 'log' in tb.name:
                say(f"🪓 {tb.name}..."); bot.lookAt(tb.position.offset(0.5, 0.5, 0.5))
                try: bot.dig(tb)
                except:
                    bot.setControlState('jump', True); time.sleep(0.1); bot.setControlState('jump', False); time.sleep(0.3)
                    try: bot.dig(tb)
                    except: pass
                for _ in range(10):
                    if check_cancel() or bot.blockAt(tb.position).name == 'air': break
                    time.sleep(0.2)
            else: break
        say("📦 Собираю..."); _do_pickup(max_dist=8.0, silent=True); say("✅ Готово!")
    except: pass
action_tree = guarded("tree")(_do_tree)

CROP_AGE = {'wheat': 7, 'carrots': 7, 'potatoes': 7, 'beetroots': 3, 'nether_wart': 3}
CROP_SEED = {'wheat': 'wheat_seeds', 'carrots': 'carrot', 'potatoes': 'potato', 'beetroots': 'beetroot_seeds', 'nether_wart': 'nether_wart'}

@guarded("harvest")
def action_harvest():
    if not bot or bot.health is None or bot.health <= 0 or not bot.entity: return
    say("🌾 Ищу урожай..."); bot.pathfinder.setMovements(movements_normal)
    hv, tf = 0, 0
    try:
        for cn, ma in CROP_AGE.items():
            if check_cancel(): break
            ids = [b.id for b in bot.registry.blocksArray if b.name == cn]
            if not ids: continue
            say(f"🔍 '{cn}'...", dedup=2.0)
            for bp in bot.findBlocks({'matching': ids, 'maxDistance': 32, 'count': 30}):
                if check_cancel() or bot.health is None or bot.health <= 0: break
                tf += 1; block = bot.blockAt(bp)
                if not block: continue
                try:
                    if int(block.getProperties().get('age', 0)) < ma: continue
                except: pass
                if cn == 'nether_wart' and bot.blockAt(bp.offset(0, -1, 0)).name != 'soul_sand': continue
                if safe_dist(bot.entity.position, bp) > 3.5:
                    bot.pathfinder.setGoal(pathfinder.goals.GoalNear(bp.x, bp.y, bp.z, 2))
                    for _ in range(15):
                        if check_cancel() or safe_dist(bot.entity.position, bp) <= 3.5: break
                        time.sleep(0.2)
                    bot.pathfinder.setGoal(None)
                try:
                    bot.lookAt(bp.offset(0.5, 0.5, 0.5)); time.sleep(0.1); bot.dig(block); hv += 1
                    say(f"✅ {block.name} ({hv})", dedup=0.5); time.sleep(0.3)
                    _do_pickup(max_dist=3.0, silent=True)
                    sn = CROP_SEED.get(cn)
                    if sn:
                        seed = next((i for i in bot.inventory.items() if i.name == sn), None)
                        if seed:
                            try: bot.equip(seed, 'hand'); time.sleep(0.1); bot.activateBlock(bot.blockAt(bp.offset(0, -1, 0)))
                            except: pass
                except: pass
    finally:
        try: bot.pathfinder.setGoal(None)
        except: pass
    restore_broken_doors()
    say(f"📊 Найдено: {tf}, собрано: {hv}")

@guarded("plow")
def action_plow(mode):
    if not bot or bot.health is None or bot.health <= 0: return
    hoe = next((i for i in bot.inventory.items() if "_hoe" in i.name), None)
    if not hoe: return say("❌ Нет тяпки!")
    try: bot.equip(hoe, 'hand'); time.sleep(0.5)
    except: return say("❌ Не смог взять тяпку.")
    center = bot.entity.position.floored(); targets = []
    if mode == 1: targets.append(center.offset(0, -1, 0))
    elif mode == 3:
        for x in range(-1, 2):
            for z in range(-1, 2): targets.append(center.offset(x, -1, z))
    else: return say("❗ !plow 1 или 3")
    p = 0
    for pos in targets:
        if check_cancel(): break
        b = bot.blockAt(pos)
        if b and b.name in ['grass_block', 'dirt']:
            try: bot.lookAt(b.position.offset(0.5, 0.5, 0.5)); bot.activateBlock(b); p += 1; time.sleep(0.3)
            except: pass
    say(f"🚜 Вспахано: {p}!")

@guarded("plant")
def action_plant(seed_name):
    if not bot or bot.health is None or bot.health <= 0: return
    sn = clean_name(seed_name); si = next((i for i in bot.inventory.items() if sn in i.name.lower()), None)
    if not si: return say(f"❌ Нет '{sn}'!")
    try: bot.equip(si, 'hand')
    except: pass
    say(f"🌱 Сажаю {sn}..."); bot.pathfinder.setMovements(movements_normal)
    fid = bot.registry.blocksByName['farmland'].id; p = 0
    try:
        for _ in range(100):
            if check_cancel() or bot.health is None or bot.health <= 0: break
            if not next((i for i in bot.inventory.items() if i.type == si.type), None): say(f"📦 Кончились! {p}"); break
            valid = next((bot.blockAt(bp) for bp in bot.findBlocks({'matching': fid, 'maxDistance': 16, 'count': 50}) if bot.blockAt(bp.offset(0, 1, 0)).name == 'air'), None)
            if not valid: say(f"🌾 Нет грядок! {p}"); break
            if not walk_until(valid.position.x, valid.position.y, valid.position.z, timeout=10, tolerance=2.5): break
            try: bot.lookAt(valid.position.offset(0.5, 1, 0.5)); time.sleep(0.15); bot.activateBlock(valid); p += 1; time.sleep(0.4)
            except: break
    finally:
        try: bot.pathfinder.setGoal(None)
        except: pass
    say(f"✅ Посажено: {p}")

@guarded("meat")
def action_meat(count):
    if not bot or bot.health is None or bot.health <= 0: return
    say(f"🥩 Охота x{count}..."); bot.pathfinder.setMovements(movements_normal)
    h = 0; animals = ['pig', 'sheep', 'cow', 'chicken', 'rabbit']
    try:
        for i in range(count):
            if check_cancel() or bot.health is None or bot.health <= 0: break
            target = next((bot.entities[eid] for eid in bot.entities if hasattr(bot.entities[eid], 'name') and bot.entities[eid].name in animals and bot.entities[eid].position and safe_dist(bot.entity.position, bot.entities[eid].position) < 32.0), None)
            if not target: say("❌ Нет животных!"); break
            tid = target.id
            try:
                bot.pathfinder.setGoal(pathfinder.goals.GoalFollow(target, 1), True); time.sleep(1.5)
                for _ in range(10):
                    if check_cancel() or tid not in bot.entities: break
                    t = bot.entities[tid]
                    if t and t.position and safe_dist(bot.entity.position, t.position) <= 3.5:
                        bot.lookAt(t.position.offset(0, 0.5, 0)); bot.attack(t); time.sleep(0.6)
                    else: bot.pathfinder.setGoal(pathfinder.goals.GoalFollow(t, 1), True); time.sleep(0.5)
                bot.pathfinder.setGoal(None); h += 1; say(f"💀 {target.name}!"); time.sleep(1.5); _do_pickup(max_dist=10.0, silent=True)
            except: pass
    finally:
        try: bot.pathfinder.setGoal(None)
        except: pass
    say(f"✅ Убито: {h}")

def _do_pickup(max_dist=20.0, silent=False):
    if not bot or bot.health is None or bot.health <= 0 or not bot.entity: return
    ti = next((bot.entities[eid] for eid in bot.entities if hasattr(bot.entities[eid], 'name') and bot.entities[eid].name == 'item' and bot.entities[eid].position and safe_dist(bot.entity.position, bot.entities[eid].position) < max_dist), None)
    if not ti:
        if not silent: say("👀 Нет предметов.")
        return
    if not silent: say("🏃 Бегу к предмету...")
    try:
        bot.pathfinder.setGoal(pathfinder.goals.GoalNear(ti.position.x, ti.position.y, ti.position.z, 1))
        for _ in range(10):
            if check_cancel() or not ti or ti.id not in bot.entities or safe_dist(bot.entity.position, ti.position) <= 1.5: break
            time.sleep(0.5)
        bot.pathfinder.setGoal(None)
    except: pass
action_pickup = guarded("pickup")(_do_pickup)

@guarded("pillar")
def action_pillar():
    if not bot or bot.health is None or bot.health <= 0: return
    bi = next((i for i in bot.inventory.items() if any(k in i.name for k in ('dirt','cobble','stone','plank','sand','log','netherrack'))), None)
    if not bi: return say("❌ Нет блоков!")
    try: bot.equip(bi, 'hand'); time.sleep(0.2)
    except: return say("❌ Не смог взять блок")
    say(f"🧱 Столб ({bi.name})...")
    for _ in range(5):
        if check_cancel(): break
        try:
            below = bot.blockAt(bot.entity.position.offset(0, -1, 0))
            if not below or below.name == 'air': break
            bot.setControlState('jump', True); time.sleep(0.2); bot.setControlState('jump', False); time.sleep(0.15)
            bot.look(bot.entity.yaw, -math.pi/2, True); time.sleep(0.05)
            bot.placeBlock(below, Vec3(0, 1, 0)); time.sleep(0.4)
        except Exception as e:
            print(f"pillar: {e}"); break
    say("✅ Готово!")

@guarded("craft")
def action_craft(item_name):
    if not bot or bot.health is None or bot.health <= 0: return
    sn = clean_name(item_name)
    try:
        bot.stopDigging(); bot.clearControlStates()
        if bot.pathfinder: bot.pathfinder.setGoal(None)
        bot.deactivateItem(); bot.unequip('hand')
    except: pass
    time.sleep(0.8)
    try:
        item = bot.registry.itemsByName.get(sn)
        if not item: return say("❌ Не знаю предмет!")
        if bot.game.gameMode == 'creative': return say(f"🪄 /give {BOT_NAME} {sn} 1")
        recipes = bot.recipesFor(item.id, None, 1, None)
        if recipes and getattr(recipes, 'length', 0) > 0:
            try: bot.craft(recipes[0], 1, None, 20000); return say(f"🛠️ Скрафтил {sn}!")
            except: pass
        table = bot.findBlock({'matching': bot.registry.blocksByName['crafting_table'].id, 'maxDistance': 32})
        if not table: return say("❌ Нет верстака!")
        if not walk_until(table.position.x, table.position.y, table.position.z, timeout=30, tolerance=2.5): return say("❌ Не дошёл.")
        bot.lookAt(table.position.offset(0.5, 0.5, 0.5)); time.sleep(0.5)
        recipes = bot.recipesFor(item.id, None, 1, table)
        if recipes and getattr(recipes, 'length', 0) > 0:
            try: bot.craft(recipes[0], 1, table, 20000); say(f"🛠️ Скрафтил {sn}!")
            except: say("⏳ Таймаут.")
        else: say("❌ Нет ресурсов!")
    except: say("❌ Ошибка крафта.")
    finally:
        try:
            if bot.currentWindow: bot.closeWindow(bot.currentWindow)
        except: pass
        try: bot.pathfinder.setGoal(None)
        except: pass

@guarded("shoot")
def action_shoot():
    if not bot or bot.health is None or bot.health <= 0 or not bot.entity: return
    target = get_closest_hostile()
    if not target: return say("🛡️ Нет целей!")
    w = next((i for i in bot.inventory.items() if 'bow' in i.name or 'crossbow' in i.name), None)
    if not w: say("🔫 Нет лука!"); return _do_attack()
    try:
        bot.equip(w, 'hand'); time.sleep(0.3); say(f"🏹 {target.name}!")
        bot.lookAt(target.position.offset(0, 1, 0)); time.sleep(0.2)
        bot.activateItem(); time.sleep(1.0); bot.deactivateItem(); time.sleep(0.3)
    except: pass
    finally:
        try: bot.deactivateItem()
        except: pass

@guarded("loop")
def action_loop(count, action_name):
    if not bot or bot.health is None or bot.health <= 0: return
    say(f"🔄 {action_name} x{count}")
    for i in range(count):
        if check_cancel() or bot.health is None or bot.health <= 0: return
        say(f"🔹 {i+1}/{count}")
        try:
            if action_name == "tree": _do_tree()
            elif action_name == "jump": bot.setControlState('jump', True); time.sleep(0.5); bot.setControlState('jump', False)
            elif action_name == "dig":
                b = bot.blockAt(bot.entity.position.offset(0, -1, 0))
                if b: bot.dig(b)
            elif action_name == "forward": bot.setControlState('forward', True); time.sleep(2); bot.setControlState('forward', False)
            elif action_name == "drop": _do_dropall()
            elif action_name == "attack": _do_attack()
        except: return
    say("✅ Цикл завершён!")

# ============ СИСТЕМА ПОСТРОЙКИ ============
BUILDINGS = {}

def _bp_giant_house():
    bp = {}
    W = 9
    FH = 4
    FL = 3
    TH = FH * FL
    B = 'oak_planks'
    for y in range(1, TH):
        for x in range(W):
            for z in range(W):
                if x in (0, W-1) or z in (0, W-1):
                    if y in (1, 2) and z == 0 and x in (W//2, W//2 - 1):
                        continue
                    bp[(x, y, z)] = B
    for y in (0, FH, 2*FH, TH):
        for x in range(W):
            for z in range(W):
                bp[(x, y, z)] = B
    return bp

BUILDINGS['giant_house'] = {
    'bp': _bp_giant_house(),
    'desc': 'гигантский 3-этажный дом 9×9, ~670 досок'
}

def _bp_to_needed(bp):
    n = {}
    for b in bp.values(): n[b] = n.get(b, 0) + 1
    return n

def _autocraft_for_build(missing):
    if not bot: return False
    crafted = False
    for miss_name in list(missing.keys()):
        if miss_name.endswith('_planks'):
            log_name = miss_name.replace('_planks', '_log')
            log_item = next((i for i in bot.inventory.items() if i.name == log_name), None)
            if not log_item: continue
            total_logs = log_item.count
            need = missing[miss_name]
            to_craft = min(total_logs, (need + 3) // 4)
            if to_craft < 1: continue
            try:
                item = bot.registry.itemsByName.get(miss_name)
                if not item: continue
                recipes = bot.recipesFor(item.id, None, 1, None)
                if recipes and getattr(recipes, 'length', 0) > 0:
                    bot.craft(recipes[0], to_craft, None, 20000)
                    crafted = True
                    say(f"🛠️ {miss_name} x{to_craft*4} из {to_craft} брёвен")
            except Exception as e:
                print(f"autocraft planks: {e}")
    if 'stick' in missing:
        planks = [i for i in bot.inventory.items() if i.name.endswith('_planks')]
        if planks:
            try:
                item = bot.registry.itemsByName.get('stick')
                if item:
                    recipes = bot.recipesFor(item.id, None, 1, None)
                    if recipes and getattr(recipes, 'length', 0) > 0:
                        bot.craft(recipes[0], 1, None, 20000)
                        crafted = True
                        say("🛠️ Палки скрафчены")
            except Exception as e:
                print(f"autocraft sticks: {e}")
    return crafted

def _find_placement_ref(block_pos):
    if not bot: return None
    neighbors = [
        (Vec3(0, -1, 0), Vec3(0, 1, 0)),
        (Vec3(0, 1, 0), Vec3(0, -1, 0)),
        (Vec3(-1, 0, 0), Vec3(1, 0, 0)),
        (Vec3(1, 0, 0), Vec3(-1, 0, 0)),
        (Vec3(0, 0, -1), Vec3(0, 0, 1)),
        (Vec3(0, 0, 1), Vec3(0, 0, -1)),
    ]
    for offset, face in neighbors:
        try:
            nb = bot.blockAt(block_pos.offset(offset.x, offset.y, offset.z))
            if nb and nb.name not in ('air', 'water', 'lava', 'flowing_water', 'flowing_lava'):
                return nb, face
        except: pass
    return None

@guarded("build")
def action_build(name, *coords):
    if not bot or not bot.entity: return
    name = clean_name(name)
    if name not in BUILDINGS:
        return say(f"❌ Нет постройки '{name}'. !buildlist")
    bp = BUILDINGS[name]['bp']
    desc = BUILDINGS[name].get('desc', '')

    if len(coords) >= 3:
        try: base = Vec3(int(float(coords[0])), int(float(coords[1])), int(float(coords[2])))
        except: return say("❌ Ошибка координат")
    else:
        yaw = bot.entity.yaw
        dx = int(round(-math.sin(yaw) * 3))
        dz = int(round(-math.cos(yaw) * 3))
        p = bot.entity.position
        base = Vec3(int(p.x) + dx, int(p.y), int(p.z) + dz)

    say(f"🏗️ {name} ({desc}) на ({int(base.x)},{int(base.y)},{int(base.z)})")

    needed = _bp_to_needed(bp)
    have = {}
    for it in bot.inventory.items():
        have[it.name] = have.get(it.name, 0) + it.count
    missing = {k: v - have.get(k, 0) for k, v in needed.items() if have.get(k, 0) < v}

    if missing and _autocraft_for_build(missing):
        have = {}
        for it in bot.inventory.items():
            have[it.name] = have.get(it.name, 0) + it.count
        missing = {k: v - have.get(k, 0) for k, v in needed.items() if have.get(k, 0) < v}

    if missing:
        detail = ", ".join(f"{k}×{v}" for k, v in sorted(missing.items(), key=lambda x: -x[1]))
        say(f"❌ Не хватает: {detail[:200]}")
        hints = []
        for mname in missing:
            if mname.endswith('_planks'): hints.append(f"!mine {mname.replace('_planks','_log')}")
            elif mname.endswith('_log'): hints.append("!loop 5 tree")
            elif mname == 'glass': hints.append("!mine sand")
            else: hints.append(f"!mine {mname}")
        say("💡 " + " | ".join(hints[:3]))
        return

    if not walk_until(base.x, base.y, base.z, timeout=30, tolerance=5.0):
        return say("❌ Не смог дойти до места стройки")

    cx, cz = 4, 4
    blocks = sorted(bp.items(), key=lambda kv: (kv[0][1], abs(kv[0][0]-cx) + abs(kv[0][2]-cz)))

    placed = 0
    failed = 0
    last_equip = None

    for (dx, dy, dz), block_name in blocks:
        if check_cancel() or bot.health is None or bot.health <= 0:
            say(f"⚠️ Прервано. Поставлено: {placed}")
            return

        pos = Vec3(base.x + dx, base.y + dy, base.z + dz)

        try:
            existing = bot.blockAt(pos)
            if existing and existing.name not in ('air', 'water', 'lava', 'flowing_water', 'flowing_lava',
                                                 'grass', 'tall_grass', 'short_grass', 'dandelion', 'poppy', 'snow'):
                placed += 1
                continue
        except: pass

        item = next((i for i in bot.inventory.items() if i.name == block_name), None)
        if not item:
            failed += 1
            continue

        if last_equip != block_name:
            try:
                bot.equip(item, 'hand'); last_equip = block_name; time.sleep(0.1)
            except:
                failed += 1
                continue

        if safe_dist(bot.entity.position, pos) > 4.0:
            try:
                bot.pathfinder.setGoal(pathfinder.goals.GoalNear(pos.x, pos.y, pos.z, 2))
                for _ in range(15):
                    if check_cancel(): break
                    if safe_dist(bot.entity.position, pos) <= 4.0: break
                    time.sleep(0.2)
                bot.pathfinder.setGoal(None)
            except: pass
            if safe_dist(bot.entity.position, pos) > 5.0:
                failed += 1
                continue

        ref = _find_placement_ref(pos)
        if not ref:
            failed += 1
            continue
        ref_block, face = ref

        try:
            bot.lookAt(pos.offset(0.5, 0.5, 0.5), True); time.sleep(0.05)
            bot.placeBlock(ref_block, face)
            placed += 1
            time.sleep(0.05)
            if placed % 10 == 0:
                say(f"🏗️ {placed}/{len(blocks)}", dedup=1.0)
        except Exception as e:
            failed += 1
            continue

    say(f"✅ Готово! Поставлено {placed}, провалено {failed}")

@guarded("buildlist")
def action_buildlist():
    if not BUILDINGS: return say("📭 Построек нет.")
    lines = []
    for name, info in BUILDINGS.items():
        bp = info['bp']
        needed = _bp_to_needed(bp)
        total = sum(needed.values())
        lines.append(f"🏗️ {name} — {info.get('desc','')} ({total} блоков)")
    say(" | ".join(lines)[:250])

# ============ ГОЛОС ============
VOICE_MAP = [
    (["ко мне", "подойди", "иди сюда"], lambda: (lambda m: action_come(m) if m else say("🎤 Нет мастера"))(get_master())),
    (["стоп", "остановись", "отмена"], lambda: (force_reset(), say("🚨 Сброс!"))),
    (["атакуй", "бей"], lambda: action_attack()),
    (["следуй за мной", "следуй"], lambda: (lambda m: action_follow_loop(m) if m else say("🎤 Нет мастера"))(get_master())),
    (["охраняй", "защищай"], lambda: (lambda m: action_guard_follow(m) if m else say("🎤 Нет мастера"))(get_master())),
    (["статус", "состояние"], lambda: action_status()),
    (["где ты", "координаты"], lambda: action_where()),
    (["поешь", "перекуси"], lambda: action_eat()),
    (["собери", "подбери"], lambda: action_pickup()),
    (["инвентарь"], lambda: action_inventory()),
    (["руби дерево", "дерево"], lambda: action_tree()),
    (["шахта", "копай вниз"], lambda: (lambda m: action_shahta(m) if m else say("🎤 Нет мастера"))(get_master())),
    (["домой", "на базу"], lambda: action_gotobase(1)),
    (["броня", "надень броню"], lambda: action_equip_best_armor()),
    (["построй дом", "строй дом"], lambda: action_build("giant_house")),
]

def handle_voice_command(text):
    if not bot or not getattr(bot, 'entity', None):
        print("🎤 Бот не в игре, команда пропущена")
        return
    text = text.lower().strip()
    if WAKE_WORD and WAKE_WORD not in text:
        return
    for phrases, action in VOICE_MAP:
        if any(p in text for p in phrases):
            print(f"🎤 → {phrases[0]}")
            def _run(a=action):
                try:
                    a()
                except Exception as e:
                    print(f"🎤 Ошибка команды: {e}")
                    try: say(f"⚠️ Голос: {e}")
                    except: pass
            threading.Thread(target=_run, daemon=True).start()
            return

def voice_loop():
    if not VOICE_AVAILABLE: return
    r = sr.Recognizer()
    r.energy_threshold = 300
    r.dynamic_energy_threshold = True
    try: mic = sr.Microphone()
    except Exception as e:
        print(f"🎤 Микрофон недоступен: {e}"); return
    print("🎤 Голосовой модуль запущен (ru-RU).")
    with mic as source:
        try: r.adjust_for_ambient_noise(source, duration=1)
        except: pass
    while True:
        try:
            with mic as source:
                audio = r.listen(source, timeout=5, phrase_time_limit=4)
            try: text = r.recognize_google(audio, language=VOICE_LANG)
            except sr.UnknownValueError: continue
            except sr.RequestError as e:
                print(f"🎤 Google API: {e}"); time.sleep(3); continue
            print(f"🎤 «{text}»")
            handle_voice_command(text)
        except sr.WaitTimeoutError: continue
        except Exception as e: print(f"🎤 Ошибка: {e}"); time.sleep(1)

# ============ СТАРТ ============
def start_bot():
    global bot, mcData, movements_normal, movements_mining, last_health, busy_action, cancel_flag, reconnect_attempts, broken_doors
    if reconnect_attempts >= MAX_RECONNECTS:
        print(f"💀 Реконнекты исчерпаны ({MAX_RECONNECTS})."); return
    try:
        bot = mineflayer.createBot({'host': HOST, 'port': PORT, 'username': BOT_NAME, 'version': False, 'hideErrors': True})
        bot.loadPlugin(pathfinder.pathfinder)

        @On(bot, 'spawn')
        def on_spawn(*args):
            global mcData, movements_normal, movements_mining, last_health, busy_action, cancel_flag, reconnect_attempts
            last_health = bot.health or 20
            with _busy_lock: busy_action, cancel_flag = None, False
            print("✅ Бот в игре!")
            try:
                mcData = require('minecraft-data')(bot.version)
                movements_normal = pathfinder.Movements(bot, mcData)
                movements_normal.canDig, movements_normal.canOpenDoors, movements_normal.scafoldingBlocks = False, True, []
                try: movements_normal.allow1by1towers, movements_normal.allowParkour, movements_normal.canOpenGates, movements_normal.canOpenTrapdoors = False, True, True, True
                except: pass
                movements_mining = pathfinder.Movements(bot, mcData)
                movements_mining.canDig, movements_mining.canOpenDoors, movements_mining.scafoldingBlocks = True, True, []
                bot.pathfinder.setMovements(movements_normal)
            except Exception as e:
                print(f"⚠️ Pathfinder init: {e}")
            say("🤖 Привет! !help")
            def stable_check():
                global reconnect_attempts
                time.sleep(30)
                if bot and bot.entity:
                    reconnect_attempts = 0
                    print("✅ Стабильно, reconnect_attempts = 0")
            threading.Thread(target=stable_check, daemon=True).start()

        @On(bot, 'blockUpdate')
        def on_block_update(*args):
            global broken_doors
            _, rest = _extract_event_args(*args)
            if len(rest) < 2: return
            old_block, new_block = rest[0], rest[1]
            try:
                if old_block and new_block and ('door' in old_block.name or 'gate' in old_block.name or 'trapdoor' in old_block.name) and new_block.name == 'air':
                    if 'half' in old_block.getProperties() and old_block.getProperties()['half'] == 'upper': return
                    broken_doors[(old_block.position.x, old_block.position.y, old_block.position.z)] = old_block.name
            except: pass

        @On(bot, 'health')
        def on_health(*args):
            global last_health
            try:
                if bot.health is None or not bot.entity: return
                if bot.health < last_health:
                    last_health = bot.health; attacker, md = None, 6.0
                    for eid in bot.entities:
                        e = bot.entities[eid]
                        if not e or not hasattr(e, 'position') or not e.position or e.username == BOT_NAME: continue
                        d = safe_dist(bot.entity.position, e.position)
                        if d < md: attacker, md = e, d
                    if attacker:
                        if getattr(attacker, 'type', None) == 'player': say(f"Ай! {attacker.username}, не бей! 🗿")
                        else:
                            try: bot.lookAt(attacker.position.offset(0, 1, 0)); bot.attack(attacker)
                            except: pass
                else: last_health = bot.health
            except: pass

        @On(bot, 'death')
        def on_death(*args):
            global last_health
            last_health = 20; force_reset(); print("💀 Бот умер.")
            try: bot.pathfinder.setGoal(None); bot.clearControlStates()
            except: pass

        @On(bot, 'chat')
        def on_chat(*args):
            _, rest = _extract_event_args(*args)
            if len(rest) < 2: return
            username, message = rest[0], rest[1]
            if username == BOT_NAME or not isinstance(message, str): return
            msg = message.strip()
            if not msg.startswith("!"):
                resp = get_chat_response(msg)
                if resp: say(resp); return
            try:
                if msg == "!help": threading.Thread(target=show_help, daemon=True).start()
                elif msg.startswith("!help "): threading.Thread(target=show_help, args=(msg.split(" ", 1)[1].strip(),), daemon=True).start()
                elif msg in ("!status", "!health"): action_status()
                elif msg == "!where": action_where()
                elif msg in ("!stop", "!cancel", "!panic", "!unstuck"): force_reset(); say("🚨 Сброс!")
                elif msg.startswith("!master "):
                    global MASTER
                    MASTER = msg.split(" ", 1)[1].strip(); say(f"👑 Мастер: {MASTER}")
                elif msg == "!tp":
                    if bot and bot.entity and _has_player(username):
                        try:
                            p = bot.players[username]
                            if p and getattr(p, 'entity', None):
                                bot.chat(f"/tp {BOT_NAME} {username}")
                        except: pass
                elif msg.startswith("!goto "):
                    p = msg.split()
                    if len(p) == 4: threading.Thread(target=action_goto, args=(p[1], p[2], p[3]), daemon=True).start()
                elif msg == "!sleep": threading.Thread(target=action_sleep, daemon=True).start()
                elif msg.startswith(("!guard", "!protect")):
                    p = msg.split(); target = p[1] if len(p) > 1 else username
                    threading.Thread(target=action_guard_follow, args=(target,), daemon=True).start()
                elif msg == "!follow":
                    if _has_player(username): threading.Thread(target=action_follow_loop, args=(username,), daemon=True).start()
                elif msg == "!come": threading.Thread(target=action_come, args=(username,), daemon=True).start()
                elif msg == "!shoot": threading.Thread(target=action_shoot, daemon=True).start()
                elif msg.startswith("!meat "):
                    try: n = int(msg.split()[1]); threading.Thread(target=action_meat, args=(n,), daemon=True).start()
                    except: pass
                elif msg == "!eat": threading.Thread(target=action_eat, daemon=True).start()
                elif msg == "!inventory": threading.Thread(target=action_inventory, daemon=True).start()
                elif msg == "!attack": threading.Thread(target=action_attack, daemon=True).start()
                elif msg == "!armor": threading.Thread(target=action_equip_best_armor, daemon=True).start()
                elif msg == "!pillar": threading.Thread(target=action_pillar, daemon=True).start()
                elif msg in ("!drop", "!dropall"): threading.Thread(target=action_dropall, daemon=True).start()
                elif msg == "!harvest": threading.Thread(target=action_harvest, daemon=True).start()
                elif msg == "!pickup": threading.Thread(target=action_pickup, daemon=True).start()
                elif msg == "!tree": threading.Thread(target=action_tree, daemon=True).start()
                elif msg == "!shahta": threading.Thread(target=action_shahta, args=(username,), daemon=True).start()
                elif msg == "!shahtastr": threading.Thread(target=action_shahtastr, args=(username,), daemon=True).start()
                elif msg.startswith("!equip "): threading.Thread(target=action_equip_specific, args=(msg.split(" ", 1)[1],), daemon=True).start()
                elif msg.startswith("!plow "):
                    try: m = int(msg.split()[1]); threading.Thread(target=action_plow, args=(m,), daemon=True).start()
                    except: pass
                elif msg.startswith(("!plant ", "!grass ")):
                    p = msg.split()
                    if len(p) >= 2: threading.Thread(target=action_plant, args=(p[1],), daemon=True).start()
                elif msg.startswith("!setbase "):
                    try: threading.Thread(target=action_setbase, args=(int(msg.split()[1]), username), daemon=True).start()
                    except: pass
                elif msg.startswith("!gotobase "):
                    try: n = int(msg.split()[1]); threading.Thread(target=action_gotobase, args=(n,), daemon=True).start()
                    except: pass
                elif msg == "!bases": threading.Thread(target=action_listbases, daemon=True).start()
                elif msg.startswith("!storage "):
                    p = msg.split()
                    if len(p) == 3: threading.Thread(target=action_storage, args=(p[1], p[2]), daemon=True).start()
                elif msg.startswith("!craft "): threading.Thread(target=action_craft, args=(msg.split(" ", 1)[1],), daemon=True).start()
                elif msg.startswith("!mine "):
                    p = msg.split()
                    if len(p) >= 2: threading.Thread(target=action_mine, args=(p[1],), daemon=True).start()
                elif msg.startswith("!loop "):
                    p = msg.split()
                    if len(p) == 3:
                        try:
                            c, a = int(p[1]), p[2].lower()
                            if a in ("tree", "jump", "dig", "forward", "drop", "attack"): threading.Thread(target=action_loop, args=(c, a), daemon=True).start()
                        except: pass
                elif msg == "!buildlist":
                    threading.Thread(target=action_buildlist, daemon=True).start()
                elif msg.startswith(("!build ", "!autobuild ")):
                    p = msg.split()
                    if len(p) >= 2:
                        name = p[1]
                        coords = p[2:5] if len(p) >= 5 else ()
                        threading.Thread(target=action_build, args=(name, *coords), daemon=True).start()
            except Exception as e: print(f"❌ команда: {e}")

        @On(bot, 'error')
        def on_error(*args):
            _, rest = _extract_event_args(*args)
            print(f"❌ Ошибка JS: {rest[0] if rest else 'unknown'}")

        @On(bot, 'kicked')
        def on_kicked(*args):
            global reconnect_attempts
            _, rest = _extract_event_args(*args)
            print(f"🛑 КИКНУЛИ! Причина: {rest[0] if rest else 'unknown'}")
            reconnect_attempts += 1

        @On(bot, 'end')
        def on_end(*args):
            global bot, reconnect_attempts
            _, rest = _extract_event_args(*args)
            reason = rest[0] if rest else 'unknown'
            force_reset()
            print(f"🔌 Отключился. Причина: {reason}")
            if bot:
                try: bot.end()
                except: pass
                bot = None
            if reconnect_attempts < MAX_RECONNECTS:
                reconnect_attempts += 1
                def recon():
                    time.sleep(5); start_bot()
                threading.Thread(target=recon, daemon=True).start()
    except Exception as e:
        print(f"❌ Ошибка создания: {e}")
        reconnect_attempts += 1
        def recon():
            time.sleep(5); start_bot()
        threading.Thread(target=recon, daemon=True).start()

if __name__ == "__main__":
    if VOICE_AVAILABLE:
        threading.Thread(target=voice_loop, daemon=True).start()
    else:
        print("ℹ️ Голос отключён (нет speech_recognition/pyaudio)")
    start_bot()
    try:
        while True: time.sleep(10)
    except KeyboardInterrupt: print("🔌 Выход...")