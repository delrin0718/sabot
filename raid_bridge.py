import os
import logging
from datetime import datetime, timedelta, timezone
import aiohttp
import discord
from discord.ext import tasks

KST = timezone(timedelta(hours=9))
GUILD = int(os.getenv("RAID_GUILD_ID", "0"))
ROLES = {int(x) for x in os.getenv("RAID_MEMBER_ROLES", "").split(",") if x.isdigit()}
STAFF = {int(x) for x in os.getenv("RAID_STAFF_ROLES", "").split(",") if x.isdigit()}
URL = os.getenv("RAID_API_URL", "").rstrip("/")
KEY = os.getenv("BOT_API_KEY", "")
PUBLIC = os.getenv("RAID_PUBLIC_URL", "https://raid-web-production-4a5ed0cf.up.railway.app")
DAYS = "월화수목금토일"
log = logging.getLogger(__name__)
NO_MENTIONS = discord.AllowedMentions.none()

async def api(path, patch=None, week=None):
    if not URL or len(KEY) < 32:
        raise RuntimeError("연동 설정 필요")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
        async with session.request("PUT" if patch is not None else "GET", URL + "/api/bot/" + path,
                headers={"Authorization": "Bearer " + KEY}, json=patch,
                params={"week": week} if week else None, allow_redirects=False) as res:
            res.raise_for_status()
            return await res.json()

def allowed(member, staff=False):
    return isinstance(member, discord.Member) and member.guild.id == GUILD and not member.pending and bool(
        {r.id for r in member.roles} & (STAFF if staff else ROLES | STAFF))

def date_at(w, day, time):
    return datetime.fromisoformat(w["week"] + "T" + time).replace(tzinfo=KST) + timedelta(days=day)

def group_line(g):
    status = {"forming":"모집 중","departed":"출발","completed":"완료"}.get(g["status"],"모집 중")
    p = g["participants"]
    if g["status"] == "forming" and len(p) >= g["size"]:
        status = "편성 완료"
    return f'{g["difficulty"]} · {g["name"]} | {DAYS[g["day"]]} {g["time"]} | {len(p)}/{g["size"]}명 · {status}'

def vacancies(g):
    p = g["participants"]
    return max(0,g["size"]*3//4-sum(x["role"]=="딜러" for x in p)),max(0,g["size"]//4-sum(x["role"]=="서포터" for x in p))

def view():
    v=discord.ui.View()
    v.add_item(discord.ui.Button(label="몽글랑 웹사이트",url=PUBLIC))
    return v

def embed(title, lines):
    return discord.Embed(title=title, description="\n".join(lines)[:3900] or "등록된 정보가 없습니다.", color=0xc6a3df)

def overview(w):
    return [f'{w["week"]} 주간 · 월드보스 이번 주 휴식' if w.get("bossPaused") else f'{w["week"]} 주간 · 월드보스 {DAYS[w["day"]]}요일 {w["time"]}',
            f'신청 {w["appliedCount"]}/{w["memberCount"]}명 · 캐릭터 {w["applicationCount"]}건',
            "신청 마감: "+("마감됨" if w["closed"] else w["deadline"] or "미설정"),
            "기존 정기 신청은 다음 주에도 유지됩니다. 월드보스는 매주 새로 신청하세요."]

def install(bot, conn):
    conn.execute("CREATE TABLE IF NOT EXISTS raid_notification_sent (event_key TEXT PRIMARY KEY, sent_at TEXT NOT NULL)")
    conn.commit()
    def channel(guild, cfg, key):
        raw=cfg.get(key,"")
        ch=guild.get_channel(int(raw)) if raw.isdigit() else None
        if not isinstance(ch,(discord.TextChannel,discord.Thread)) or ch.guild.id!=GUILD:
            return None
        return ch

    async def guard(i, staff=False):
        if i.guild_id != GUILD or not allowed(i.user,staff):
            await i.response.send_message("몽글랑 길드원 또는 운영진 권한이 필요합니다.",ephemeral=True)
            return False
        await i.response.defer(ephemeral=True)
        return True

    async def query(i, kind):
        if not await guard(i): return
        try:
            w=await api("schedule")
            if kind=="내일정":
                lines=[group_line(g)+"\n"+", ".join(p["name"] for p in g["participants"] if p["memberId"]==str(i.user.id))
                       for g in w["groups"] if any(p["memberId"]==str(i.user.id) for p in g["participants"])]
                if not w.get("bossPaused") and any(p["memberId"]==str(i.user.id) for p in w["worldBoss"]):
                    lines.append(f'월드보스 · {DAYS[w["day"]]} {w["time"]}')
            elif kind=="빈자리":
                lines=[]
                for g in w["groups"]:
                    d,s=vacancies(g)
                    if g["status"]=="forming" and (d or s):
                        lines.append(group_line(g)+f" · 딜러 {d}, 서포터 {s} 자리")
                lines.append("전투력 및 일정 조건은 웹사이트에서 확인하세요.")
            elif kind=="공대현황": lines=[group_line(g) for g in w["groups"]]
            elif kind=="월드보스": lines=["이번 주 월드보스는 쉬어갑니다."] if w.get("bossPaused") else [f'{DAYS[w["day"]]}요일 {w["time"]} · 참석 {len(w["worldBoss"])}명']+[p["name"] for p in w["worldBoss"]]
            else: lines=overview(w)
            await i.followup.send(embed=embed(kind,lines),view=view(),ephemeral=True,allowed_mentions=NO_MENTIONS)
        except Exception:
            await i.followup.send("웹사이트 연결을 확인해 주세요.",ephemeral=True)

    @bot.tree.command(name="웹사이트",description="몽글랑 레이드 웹사이트")
    async def website(i:discord.Interaction):
        if await guard(i): await i.followup.send(view=view(),ephemeral=True)
    @bot.tree.command(name="내일정",description="내 공대 및 월드보스 일정")
    async def mine(i:discord.Interaction): await query(i,"내일정")
    @bot.tree.command(name="레이드현황",description="이번 주 신청 현황")
    async def raids(i:discord.Interaction): await query(i,"레이드현황")
    @bot.tree.command(name="공대현황",description="이번 주 공대 현황")
    async def groups(i:discord.Interaction): await query(i,"공대현황")
    @bot.tree.command(name="빈자리",description="모집 중인 공대의 빈자리")
    async def empty(i:discord.Interaction): await query(i,"빈자리")
    @bot.tree.command(name="월드보스",description="월드보스 참석 현황")
    async def boss(i:discord.Interaction): await query(i,"월드보스")

    async def set_channel(i,ch,key):
        if not await guard(i,True): return
        try:
            cfg=await api("settings")
            other="alertChannel" if key=="noticeChannel" else "noticeChannel"
            if cfg[other]==str(ch.id):
                await i.followup.send("공지와 알림은 다른 채널로 지정해 주세요.",ephemeral=True);return
            perms=ch.permissions_for(i.guild.me)
            if not (perms.view_channel and perms.send_messages and perms.embed_links):
                await i.followup.send("봇의 채널 보기, 메시지 보내기, 링크 임베드 권한을 확인하세요.",ephemeral=True);return
            await api("settings",{key:str(ch.id)})
            await i.followup.send(f"설정 완료: {ch.mention}",ephemeral=True)
        except Exception: await i.followup.send("설정 저장 실패",ephemeral=True)

    @bot.tree.command(name="레이드공지채널설정",description="레이드 공지 채널 지정")
    async def notice_channel(i:discord.Interaction, 채널:discord.TextChannel): await set_channel(i,채널,"noticeChannel")
    @bot.tree.command(name="레이드알림채널설정",description="레이드 알림 채널 지정")
    async def alert_channel(i:discord.Interaction, 채널:discord.TextChannel): await set_channel(i,채널,"alertChannel")
    @bot.tree.command(name="레이드알림설정",description="자동 공지와 알림 활성화")
    async def configure(i:discord.Interaction, 주간공지:bool, 마감24시간:bool, 마감1시간:bool, 출발알림:bool, 월드보스:bool):
        if not await guard(i,True): return
        try:
            cfg=await api("settings")
            if (주간공지 and not cfg["noticeChannel"]) or ((마감24시간 or 마감1시간 or 출발알림 or 월드보스) and not cfg["alertChannel"]):
                await i.followup.send("먼저 채널을 지정해 주세요.",ephemeral=True);return
            await api("settings",dict(weekly=주간공지,deadline24=마감24시간,deadline1=마감1시간,departure=출발알림,boss=월드보스))
            await i.followup.send("자동 알림 설정 저장 완료",ephemeral=True)
        except Exception: await i.followup.send("설정 저장 실패",ephemeral=True)

    async def manual(i, group_only):
        if not await guard(i,True): return
        try:
            cfg=await api("settings"); w=await api("schedule")
            ch=channel(i.guild,cfg,"noticeChannel")
            if not ch: await i.followup.send("공지 채널을 먼저 지정하세요.",ephemeral=True);return
            await ch.send(embed=embed("공대 편성 안내" if group_only else "주간 레이드 안내",
                [group_line(g) for g in w["groups"]] if group_only else overview(w)),view=view(),allowed_mentions=NO_MENTIONS)
            await i.followup.send("공지 발송 완료",ephemeral=True)
        except Exception: await i.followup.send("공지 발송 실패",ephemeral=True)
    @bot.tree.command(name="레이드공지",description="주간 레이드 공지 발송")
    async def notice(i:discord.Interaction): await manual(i,False)
    @bot.tree.command(name="공대공지",description="공대 편성 공지 발송")
    async def group_notice(i:discord.Interaction): await manual(i,True)
    @bot.tree.command(name="연동상태",description="웹사이트 연동 확인")
    async def health(i:discord.Interaction):
        if not await guard(i,True): return
        try:
            cfg=await api("settings");await api("schedule")
            await i.followup.send("연동 정상 · 공지 채널 "+("설정됨" if channel(i.guild,cfg,"noticeChannel") else "미설정")+" · 알림 채널 "+("설정됨" if channel(i.guild,cfg,"alertChannel") else "미설정"),ephemeral=True)
        except Exception: await i.followup.send("연동 실패: API 설정을 확인하세요.",ephemeral=True)

    async def emit(ch,key,title,lines,ids=()):
        if not ch: return
        cur=conn.execute("INSERT OR IGNORE INTO raid_notification_sent VALUES (?,?)",(key,datetime.now(KST).isoformat()))
        conn.commit()
        if cur.rowcount!=1: return
        # Reserve before sending: avoid duplicates even after a crash. Definite permission failures can be retried.
        users=[m for raw in set(ids) if str(raw).isdigit() and (m:=ch.guild.get_member(int(raw))) and allowed(m)]
        try:
            await ch.send(content=" ".join(m.mention for m in users) or None,embed=embed(title,lines),view=view(),
                allowed_mentions=discord.AllowedMentions(everyone=False,roles=False,users=users,replied_user=False))
        except (discord.Forbidden,discord.NotFound):
            conn.execute("DELETE FROM raid_notification_sent WHERE event_key=?",(key,));conn.commit()
            raise

    async def reconcile_member(guild, user_id):
        if guild.id != GUILD or not ROLES or not STAFF:
            return
        try:
            member = await guild.fetch_member(int(user_id))
        except discord.NotFound as e:
            if e.code != 10007:
                raise
            await api("member-purge", {"id": str(user_id), "guildId": str(GUILD), "absent": True, "roles": []})
            return
        if not member.pending and not allowed(member):
            await api("member-purge", {"id": str(user_id), "guildId": str(GUILD), "absent": False, "roles": [str(r.id) for r in member.roles]})

    async def member_removed(payload):
        if payload.guild_id != GUILD:
            return
        guild = bot.get_guild(GUILD)
        if guild:
            try:
                await reconcile_member(guild, payload.user.id)
            except Exception as e:
                log.warning("Member purge deferred: %s", type(e).__name__)

    async def member_updated(before, after):
        if after.guild.id == GUILD and allowed(before) and not allowed(after) and not after.pending:
            try:
                await reconcile_member(after.guild, after.id)
            except Exception as e:
                log.warning("Member role purge deferred: %s", type(e).__name__)

    bot.add_listener(member_removed, "on_raw_member_remove")
    bot.add_listener(member_updated, "on_member_update")
    last_reconcile = None

    @tasks.loop(seconds=60)
    async def poll():
        if not URL or not KEY or not GUILD: return
        guild=bot.get_guild(GUILD)
        if not guild: return
        nonlocal last_reconcile
        try:
            now = datetime.now(KST)
            if last_reconcile is None or now - last_reconcile >= timedelta(minutes=5):
                try:
                    registry = await api("members")
                    for user_id in registry["ids"]:
                        try:
                            await reconcile_member(guild, user_id)
                        except Exception as e:
                            log.warning("Member reconciliation deferred: %s", type(e).__name__)
                    last_reconcile = now
                except Exception as e:
                    log.warning("Member registry unavailable: %s", type(e).__name__)
            cfg=await api("settings")
            if not any(cfg[k] for k in ("weekly","deadline24","deadline1","departure","boss")): return
            now=datetime.now(KST); w=await api("schedule")
            notice_ch=channel(guild,cfg,"noticeChannel"); alert_ch=channel(guild,cfg,"alertChannel")
            if notice_ch and alert_ch and notice_ch.id==alert_ch.id: return
            def due(t): return t <= now < t+timedelta(minutes=3)
            if cfg["weekly"] and due(date_at(w,2,cfg["weeklyTime"])):
                await emit(notice_ch,w["week"]+":weekly","몽글랑 주간 레이드 안내",overview(w))
            if w["deadline"] and not w["closed"]:
                deadline=datetime.fromisoformat(w["deadline"])
                if deadline.tzinfo is None: deadline=deadline.replace(tzinfo=KST)
                for hours,k in [(24,"deadline24"),(1,"deadline1")]:
                    if cfg[k] and due(deadline-timedelta(hours=hours)):
                        await emit(alert_ch,w["week"]+":"+k+":"+deadline.isoformat(),f"신청 마감 {hours}시간 전",overview(w))
            events={}
            if cfg["departure"]:
                for g in w["groups"]:
                    t=date_at(w,g["day"],g["time"])
                    if g["status"]=="forming" and g["participants"] and due(t-timedelta(minutes=cfg["departureMinutes"])):
                        events.setdefault(t,[]).append((g["id"],group_line(g),[p["memberId"] for p in g["participants"]]))
            if cfg["boss"] and not w.get("bossPaused"):
                t=date_at(w,w["day"],w["time"])
                if due(t-timedelta(minutes=cfg["bossMinutes"])):
                    events.setdefault(t,[]).append(("boss","월드보스 · "+DAYS[w["day"]]+" "+w["time"],[p["memberId"] for p in w["worldBoss"]]))
            for t,items in events.items():
                fresh=[(key,line,ids) for key,line,ids in items if not conn.execute("SELECT 1 FROM raid_notification_sent WHERE event_key=?",(w["week"]+":"+key+":"+t.isoformat(),)).fetchone()]
                if not fresh or not alert_ch: continue
                # Record each event individually, combine simultaneous reminders.
                keys=[w["week"]+":"+key+":"+t.isoformat() for key,_,_ in fresh]
                batch="batch:"+":".join(keys)
                await emit(alert_ch,batch,"레이드 출발 안내",[line for _,line,_ in fresh],[u for _,_,ids in fresh for u in ids])
                conn.executemany("INSERT OR IGNORE INTO raid_notification_sent VALUES (?,?)",[(k,now.isoformat()) for k in keys]);conn.commit()
        except Exception as e:
            log.warning("Raid bridge poll failed: %s",type(e).__name__)
    @poll.before_loop
    async def before(): await bot.wait_until_ready()
    return poll
