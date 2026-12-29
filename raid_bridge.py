import os
import asyncio
import uuid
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
    conn.execute("CREATE TABLE IF NOT EXISTS raid_web_panels (guild TEXT, channel TEXT, message TEXT NOT NULL, PRIMARY KEY(guild,channel))")
    conn.execute("CREATE TABLE IF NOT EXISTS raid_notification_sent (event_key TEXT PRIMARY KEY, sent_at TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS raid_promo_receipts (job TEXT PRIMARY KEY, message TEXT NOT NULL, error TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS raid_voice_rooms (week TEXT, gid TEXT, channel TEXT, empty_since TEXT, PRIMARY KEY(week,gid))")
    conn.execute("CREATE TABLE IF NOT EXISTS raid_membership_counts (day TEXT, event TEXT, count INTEGER NOT NULL, PRIMARY KEY(day,event))")
    conn.commit()
    def membership_count(event):
        conn.execute("INSERT INTO raid_membership_counts VALUES (?,?,1) ON CONFLICT(day,event) DO UPDATE SET count=count+1",(datetime.now(KST).date().isoformat(),event));conn.commit()
    def channel(guild, cfg, key):
        raw=cfg.get(key,"")
        ch=guild.get_channel(int(raw)) if raw.isdigit() else None
        if not isinstance(ch,(discord.TextChannel,discord.Thread)) or ch.guild.id!=GUILD:
            return None
        return ch

    async def process_promos(guild):
        for j in (await api("promos"))["jobs"]:
            receipt=conn.execute("SELECT message,error FROM raid_promo_receipts WHERE job=?",(j["job"],)).fetchone()
            if receipt:
                await api("promos",dict(job=j["job"],message=receipt[0],error=receipt[1]))
                continue
            mid=j["message"]; err=""
            try:
                ch=channel(guild,{"promo":j["channel"]},"promo")
                if ch is None:
                    ch=await guild.fetch_channel(int(j["channel"]))
                if not isinstance(ch,(discord.TextChannel,discord.Thread)) or ch.guild.id!=GUILD:
                    raise ValueError("홍보 채널을 확인해 주세요.")
                if j["action"]=="delete":
                    try:
                        msg=await ch.fetch_message(int(mid))
                        if msg.author.id!=bot.user.id: raise ValueError("몽글봇 메시지가 아닙니다.")
                        await msg.delete()
                    except discord.NotFound as e:
                        if e.code!=10008: raise
                    mid=""
                else:
                    p=j["payload"]; d=p["dealers"]; s=p["supports"]; size=p["size"]
                    status={"forming":"모집 중","departed":"진행 중","completed":"완료"}.get(p["status"],"모집 중")
                    if p["status"]=="forming" and d+s>=size: status="모집 완료"
                    em=discord.Embed(title="⚔️ "+p["name"],description="몽글랑 · "+p["kind"]+" 레이드 · "+status,color=0xb99bd8)
                    em.add_field(name="출발 일정",value=p["date"]+" ("+DAYS[p["day"]]+") "+p["time"])
                    em.add_field(name="숙련도",value=p["proficiency"])
                    em.add_field(name="요구 전투력",value=f'{p["power"]:,} 이상')
                    em.add_field(name="모집 인원",value=f'{d+s}/{size}명')
                    em.add_field(name="⚔️ 딜러",value=f'{d}/{size*3//4} · {max(0,size*3//4-d)}자리 남음')
                    em.add_field(name="🎵 서포터",value=f'{s}/{size//4} · {max(0,size//4-s)}자리 남음')
                    em.set_footer(text="공대장: "+p["leader"]+" · 수동 업데이트")
                    v=discord.ui.View()
                    v.add_item(discord.ui.Button(label="웹앱에서 참가 신청" if p["status"]=="forming" else "웹앱에서 확인",url=PUBLIC))
                    msg=None
                    if mid:
                        try: msg=await ch.fetch_message(int(mid))
                        except discord.NotFound as e:
                            if e.code!=10008: raise
                        if msg and msg.author.id!=bot.user.id: raise ValueError("몽글봇 메시지가 아닙니다.")
                    if msg: await msg.edit(embed=em,view=v,allowed_mentions=NO_MENTIONS)
                    else:
                        msg=await ch.send(embed=em,view=v,allowed_mentions=NO_MENTIONS)
                        mid=str(msg.id)
            except discord.Forbidden: err="몽글봇의 채널 보기, 메시지 보내기, 임베드 및 메시지 기록 읽기 권한을 확인하세요."
            except discord.NotFound: err="홍보 채널을 찾을 수 없습니다."
            except ValueError as e: err=str(e)[:300]
            except Exception: err="디스코드 처리 실패. 잠시 후 다시 시도하세요."
            conn.execute("INSERT OR REPLACE INTO raid_promo_receipts VALUES (?,?,?)",(j["job"],mid,err));conn.commit()
            await api("promos",dict(job=j["job"],message=mid,error=err))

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

    def guild_links():
        planner = PUBLIC.rstrip("/")
        invite = "https://discord.gg/jJV2DHeDTC"
        e = discord.Embed(
            title="🌸 몽글랑 길드 안내",
            description="레이드 일정과 길드 소식을 아래에서 확인하세요.",
            color=0xB99BD8,
        )
        e.add_field(name="📅 레이드 플래너", value=f"몽글랑 길드원 전용 레이드 관리 웹앱입니다. 디스코드 계정으로 로그인해 이용하세요.\n\n• 주간 레이드 일정 및 공대 모집·참가 신청\n• 캐릭터 등록 및 전투력 갱신\n• 개인 숙제 체크리스트 및 골드 수익 관리\n• 월드보스 참석 신청 및 길드원 명단 확인\n\n{planner}", inline=False)
        e.add_field(name="💬 길드 디스코드", value=f"길드 공지를 확인하고 레이드 음성 채널에 참여하세요.\n{invite}", inline=False)
        e.set_footer(text="두 주소 복사를 누르면 브라우저에서 두 링크를 한 번에 복사할 수 있어요.")
        v = discord.ui.View(timeout=None)
        v.add_item(discord.ui.Button(label="레이드 플래너", emoji="📅", url=planner))
        v.add_item(discord.ui.Button(label="길드 디스코드", emoji="💬", url=invite))
        v.add_item(discord.ui.Button(label="두 주소 복사", emoji="📋", url=planner + "/?copy=guild-links"))
        return e, v

    @bot.tree.command(name="웹사이트",description="몽글랑 레이드 플래너와 길드 디스코드 안내")
    async def website(i:discord.Interaction):
        if await guard(i):
            e, v = guild_links()
            await i.followup.send(embed=e, view=v, ephemeral=True)
    web_panel_lock = asyncio.Lock()

    @bot.tree.command(name="웹앱패널생성",description="현재 채널에 상시 웹앱 접속 패널 생성 또는 업데이트")
    async def web_panel(i:discord.Interaction):
        if not await guard(i, True):
            return
        ch = i.channel
        if not isinstance(ch, discord.TextChannel):
            await i.followup.send("일반 텍스트 채널에서 실행해 주세요.", ephemeral=True)
            return
        async with web_panel_lock:
            try:
                e, v = guild_links()
                row = conn.execute("SELECT message FROM raid_web_panels WHERE guild=? AND channel=?", (str(i.guild_id), str(ch.id))).fetchone()
                msg = None
                if row:
                    try:
                        msg = await ch.fetch_message(int(row[0]))
                    except discord.NotFound as ex:
                        if ex.code != 10008:
                            raise
                    if msg and msg.author.id != bot.user.id:
                        raise ValueError("저장된 패널이 몽글봇 메시지가 아닙니다.")
                if msg:
                    await msg.edit(embed=e, view=v, allowed_mentions=NO_MENTIONS)
                else:
                    msg = await ch.send(embed=e, view=v, allowed_mentions=NO_MENTIONS)
                conn.execute("INSERT OR REPLACE INTO raid_web_panels VALUES (?,?,?)", (str(i.guild_id), str(ch.id), str(msg.id)))
                conn.commit()
                pinned = msg.pinned
                if not pinned:
                    try:
                        await msg.pin(reason="몽글랑 웹앱 상시 접속 패널")
                        pinned = True
                    except discord.HTTPException:
                        pass
                await i.followup.send(f"웹앱 패널 등록 완료: {msg.jump_url}" + (" (고정 완료)" if pinned else " (메시지 고정 권한이 없어 고정하지 못했습니다.)"), ephemeral=True)
            except (discord.HTTPException, ValueError) as ex:
                log.warning("웹앱 패널 등록 실패: %s", type(ex).__name__)
                await i.followup.send("패널 등록 실패: 봇의 채널 보기, 메시지 보내기, 메시지 기록 보기 및 링크 임베드 권한을 확인해 주세요.", ephemeral=True)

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

    voice_lock=asyncio.Lock()

    async def voice_state_changed(member,before,after):
        if member.guild.id!=GUILD or before.channel==after.channel: return
        # Record occupancy changes for tracked rooms only, including guests.
        for ch in (before.channel,after.channel):
            if ch and conn.execute("SELECT 1 FROM raid_voice_rooms WHERE channel=?",(str(ch.id),)).fetchone():
                conn.execute("UPDATE raid_voice_rooms SET empty_since=? WHERE channel=?",("" if ch.members else datetime.now(KST).isoformat(),str(ch.id)));conn.commit()
        if member.bot or not allowed(member) or not isinstance(after.channel,discord.VoiceChannel): return
        try:
            cfg=await api("settings")
            trigger=cfg.get("voiceTrigger","")
            if str(after.channel.id)!=trigger: return
            async with voice_lock:
                guild=member.guild
                if not member.voice or member.voice.channel!=after.channel: return
                category=guild.get_channel(int(cfg["voiceCategory"])) if cfg.get("voiceCategory","").isdigit() else None
                if not isinstance(category,discord.CategoryChannel): return
                if conn.execute("SELECT 1 FROM raid_voice_rooms WHERE channel=?",(trigger,)).fetchone(): return
                me=guild.me
                if not me or not category.permissions_for(me).manage_channels or not after.channel.permissions_for(me).move_members: return
                names={ch.name for ch in category.channels}
                n=1
                while f"레이드 {n}번방" in names: n+=1
                ch=await guild.create_voice_channel(f"레이드 {n}번방",category=category,user_limit=8,reason="몽글랑 기준 음성채널 입장")
                conn.execute("INSERT INTO raid_voice_rooms VALUES (?,?,?,?)",("auto",uuid.uuid4().hex,str(ch.id),datetime.now(KST).isoformat()));conn.commit()
                if member.voice and member.voice.channel==after.channel:
                    perms=ch.permissions_for(member)
                    if perms.view_channel and perms.connect and ch.permissions_for(me).move_members and ch.permissions_for(me).connect:
                        await member.move_to(ch,reason="몽글랑 임시 레이드 음성채널")
        except Exception as e:
            log.warning("Automatic raid voice creation/move failed: %s",type(e).__name__)

    bot.add_listener(voice_state_changed,"on_voice_state_update")

    @bot.tree.command(name="레이드음성채널",description="내 공대 전용 임시 음성채널 만들기")
    async def raid_voice(i:discord.Interaction, 공대이름:str):
        if not await guard(i): return
        try:
            w=await api("schedule"); cfg=await api("settings")
            groups=[g for g in w["groups"] if g["name"]==공대이름 and g["status"]!="completed" and (g.get("createdBy")==str(i.user.id) or allowed(i.user,True))]
            if len(groups)!=1:
                await i.followup.send("현재 주차의 본인 공대 이름을 정확히 입력해 주세요. 이름이 중복되면 운영진에게 문의하세요.",ephemeral=True);return
            g=groups[0]; category=i.guild.get_channel(int(cfg["voiceCategory"])) if cfg.get("voiceCategory","").isdigit() else None
            if not isinstance(category,discord.CategoryChannel) or not category.permissions_for(i.guild.me).manage_channels:
                await i.followup.send("운영진에게 음성 카테고리 설정 및 몽글봇 채널 관리 권한을 요청하세요.",ephemeral=True);return
            existing=conn.execute("SELECT channel FROM raid_voice_rooms WHERE week=? AND gid=?",(w["week"],g["id"])).fetchone()
            if existing:
                ch=i.guild.get_channel(int(existing[0]))
                if ch:
                    await i.followup.send("이미 생성된 음성채널: "+ch.mention,ephemeral=True);return
            ch=await i.guild.create_voice_channel(("레이드 · "+g["name"])[:100],category=category,user_limit=8,reason="몽글랑 임시 레이드 음성채널")
            conn.execute("INSERT OR REPLACE INTO raid_voice_rooms VALUES (?,?,?,?)",(w["week"],g["id"],str(ch.id),datetime.now(KST).isoformat()));conn.commit()
            await i.followup.send("음성채널 생성 완료: "+ch.mention+" · 10분간 비어 있으면 자동 삭제됩니다.",ephemeral=True)
        except Exception: await i.followup.send("음성채널 생성 실패. 카테고리 및 봇 권한을 확인하세요.",ephemeral=True)

    async def cleanup_voice(guild):
        now=datetime.now(KST)
        for week,gid,cid,empty in conn.execute("SELECT week,gid,channel,empty_since FROM raid_voice_rooms").fetchall():
            ch=guild.get_channel(int(cid))
            if not ch:
                try: ch=await guild.fetch_channel(int(cid))
                except discord.NotFound:
                    conn.execute("DELETE FROM raid_voice_rooms WHERE week=? AND gid=?",(week,gid));conn.commit();continue
                except discord.HTTPException: continue
            if not isinstance(ch,discord.VoiceChannel): continue
            if ch.user_limit!=8:
                try: await ch.edit(user_limit=8,reason="몽글랑 임시 음성채널 8인 고정")
                except discord.HTTPException: pass
            if ch.members:
                if empty: conn.execute("UPDATE raid_voice_rooms SET empty_since='' WHERE week=? AND gid=?",(week,gid))
            elif not empty: conn.execute("UPDATE raid_voice_rooms SET empty_since=? WHERE week=? AND gid=?",(now.isoformat(),week,gid))
            elif now-datetime.fromisoformat(empty)>=timedelta(minutes=10):
                try: await ch.delete(reason="몽글랑 임시 음성채널 10분 미사용")
                except discord.NotFound: pass
                except discord.HTTPException: continue
                conn.execute("DELETE FROM raid_voice_rooms WHERE week=? AND gid=?",(week,gid))
            conn.commit()

    async def activity_report(guild,cfg):
        now=datetime.now(KST)
        if not cfg.get("report") or now.weekday()!=0 or now.hour<10: return
        ch=channel(guild,cfg,"reportChannel")
        if not ch or ch.permissions_for(guild.default_role).view_channel: return
        if any(ch.permissions_for(role).view_channel for rid in ROLES if (role:=guild.get_role(rid))): return
        if any(not m.bot and not allowed(m,True) and ch.permissions_for(m).view_channel for m in guild.members): return
        date=(now.date()-timedelta(days=7)).isoformat()
        a=await api("activity",week=date); members=a["members"]
        active=[m for m in members if m["count"]]; absent=[m for m in members if m["away"]]; inactive=[m for m in members if not m["count"] and not m["away"]]
        changes=dict(conn.execute("SELECT event,SUM(count) FROM raid_membership_counts WHERE day>=? AND day<? GROUP BY event",(date,now.date().isoformat())).fetchall())
        lines=[f'{date} 주간 · 전체 {len(members)}명 · 참여 {len(active)}명 · 부재 {len(absent)}명',
               "월드보스: "+("휴식" if a["paused"] else f'{sum(m["boss"] for m in members)}명 신청'),
               "미참여(부재 제외): "+(", ".join(m["name"] for m in inactive) or "없음"),
               "부재: "+(", ".join(m["name"] for m in absent) or "없음"),
               f'길드원 역할 신규 {changes.get("join",0)}건 · 탈퇴/역할 해제 {changes.get("leave",0)}건 (기능 도입 이후)',
               "완료 처리된 레이드 기준 · 월드보스는 신청 기준"]
        await emit(ch,date+":activity-report","몽글랑 주간 활동 보고서",lines)

    async def set_channel(i,ch,key):
        if not await guard(i,True): return
        try:
            cfg=await api("settings")
            other="alertChannel" if key=="noticeChannel" else "noticeChannel"
            if key!="promoChannel" and cfg[other]==str(ch.id):
                await i.followup.send("공지와 알림은 다른 채널로 지정해 주세요.",ephemeral=True);return
            perms=ch.permissions_for(i.guild.me)
            if not (perms.view_channel and perms.send_messages and perms.embed_links):
                await i.followup.send("봇의 채널 보기, 메시지 보내기, 링크 임베드 권한을 확인하세요.",ephemeral=True);return
            await api("settings",{key:str(ch.id)})
            await i.followup.send(f"설정 완료: {ch.mention}",ephemeral=True)
        except Exception: await i.followup.send("설정 저장 실패",ephemeral=True)

    @bot.tree.command(name="공대홍보채널설정",description="수동 공대 홍보 채널 지정")
    async def promo_channel(i:discord.Interaction, 채널:discord.TextChannel): await set_channel(i,채널,"promoChannel")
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
            cached=getattr(payload,"member",None)
            if cached and allowed(cached): membership_count("leave")
            try:
                await reconcile_member(guild, payload.user.id)
            except Exception as e:
                log.warning("Member purge deferred: %s", type(e).__name__)

    async def member_updated(before, after):
        if after.guild.id == GUILD and not allowed(before) and allowed(after): membership_count("join")
        if after.guild.id == GUILD and allowed(before) and not allowed(after) and not after.pending:
            membership_count("leave")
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
            try: await process_promos(guild)
            except Exception as e: log.warning("Promo queue unavailable: %s",type(e).__name__)
            cfg=await api("settings")
            try: await cleanup_voice(guild)
            except Exception as e: log.warning("Voice cleanup failed: %s",type(e).__name__)
            try: await activity_report(guild,cfg)
            except Exception as e: log.warning("Activity report failed: %s",type(e).__name__)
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
