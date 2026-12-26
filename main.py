import os
import json
import sqlite3

import aiohttp
import discord
from discord.ext import commands
from discord import app_commands

TOKEN = os.getenv("TOKEN")
LOSTARK_API_KEY = os.getenv("LOSTARK_API_KEY")

intents = discord.Intents.default()
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)

DB_PATH = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", ".") + "/lostark_bot.db"
conn = sqlite3.connect(DB_PATH)
cursor = conn.cursor()

# =========================
# DB
# =========================
cursor.execute("""
CREATE TABLE IF NOT EXISTS rosters (
    user_id INTEGER PRIMARY KEY,
    roster_data TEXT
)
""")

cursor.execute("""
CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id INTEGER PRIMARY KEY,
    suggestion_channel_id INTEGER,
    suggestion_staff_role_id INTEGER,
    suggestion_panel_message_id INTEGER,
    verify_channel_id INTEGER,
    intro_channel_id INTEGER,
    selfrole_channel_id INTEGER,
    member_role_id INTEGER,
    newbie_role_id INTEGER,
    guest_role_id INTEGER
)
""")

cursor.execute("""
CREATE TABLE IF NOT EXISTS suggestion_counters (
    guild_id INTEGER PRIMARY KEY,
    last_number INTEGER NOT NULL DEFAULT 0
)
""")

cursor.execute("""
CREATE TABLE IF NOT EXISTS suggestions (
    thread_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    suggestion_number INTEGER NOT NULL,
    author_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    message_id INTEGER
)
""")
conn.commit()


def ensure_column(table, column, col_type):
    cursor.execute(f"PRAGMA table_info({table})")
    columns = [row[1] for row in cursor.fetchall()]
    if column not in columns:
        cursor.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")
        conn.commit()


for col in [
    "suggestion_channel_id",
    "suggestion_staff_role_id",
    "suggestion_panel_message_id",
    "verify_channel_id",
    "intro_channel_id",
    "selfrole_channel_id",
    "member_role_id",
    "newbie_role_id",
    "guest_role_id",
]:
    ensure_column("guild_settings", col, "INTEGER")

# =========================
# Constants
# =========================
POSITION_ROLES = ["⚔️ 딜러", "🎵 서포터"]
DAY_ROLES = ["📅 평일", "🌴 주말", "🗓️ 둘 다"]
STYLE_ROLES = ["⚡ 빠른 클리어", "🍃 여유로운 진행"]
SUPPORT_ROLES = ["📢 공대장 가능", "🐣 트라이 도우미", "🤝 둘 다 가능"]
LEGACY_DAY_ROLES = ["🌙 밤반", "☀️ 낮반", "🌌 새벽반"]
LEGACY_STYLE_ROLES = ["🐣 트라이 선호", "🔥 숙련 선호", "🤝 숙련도 상관없음"]

# =========================
# Generic helpers
# =========================
def set_guild_value(guild_id, key, value):
    cursor.execute(
        f"""
        INSERT INTO guild_settings (guild_id, {key})
        VALUES (?, ?)
        ON CONFLICT(guild_id)
        DO UPDATE SET {key}=excluded.{key}
        """,
        (guild_id, value),
    )
    conn.commit()


def get_guild_value(guild_id, key):
    cursor.execute(f"SELECT {key} FROM guild_settings WHERE guild_id = ?", (guild_id,))
    row = cursor.fetchone()
    return row[0] if row else None


def get_item_level(character):
    return (
        character.get("ItemMaxLevel")
        or character.get("ItemAvgLevel")
        or character.get("ItemLevel")
        or "레벨없음"
    )


def load_roster(user_id):
    cursor.execute("SELECT roster_data FROM rosters WHERE user_id = ?", (user_id,))
    row = cursor.fetchone()
    return json.loads(row[0]) if row else []


def save_roster(user_id, new_data):
    existing = load_roster(user_id)
    by_name = {c["CharacterName"]: c for c in existing}
    for char in new_data:
        by_name[char["CharacterName"]] = char

    merged = list(by_name.values())
    cursor.execute(
        "REPLACE INTO rosters (user_id, roster_data) VALUES (?, ?)",
        (user_id, json.dumps(merged, ensure_ascii=False)),
    )
    conn.commit()


def clear_roster(user_id):
    cursor.execute("DELETE FROM rosters WHERE user_id = ?", (user_id,))
    conn.commit()


async def fetch_lostark_siblings(character_name):
    url = f"https://developer-lostark.game.onstove.com/characters/{character_name}/siblings"
    headers = {"accept": "application/json", "authorization": LOSTARK_API_KEY}

    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers=headers) as response:
            if response.status != 200:
                print("LostArk API status:", response.status)
                print(await response.text())
                return None
            return await response.json()


SELF_ROLE_RENAMES = {
    "평일": "📅 평일",
    "주말": "🌴 주말",
    "둘 다": "🗓️ 둘 다",
    "빠른 클리어": "⚡ 빠른 클리어",
    "여유로운 진행": "🍃 여유로운 진행",
    "공대장 가능": "📢 공대장 가능",
    "트라이 도우미": "🐣 트라이 도우미",
    "둘 다 가능": "🤝 둘 다 가능"
}
SELF_ROLE_OLD_NAMES = {new: old for old, new in SELF_ROLE_RENAMES.items()}


def find_role(guild, role_name):
    role = discord.utils.get(guild.roles, name=role_name)
    if role is None and role_name in SELF_ROLE_OLD_NAMES:
        role = discord.utils.get(guild.roles, name=SELF_ROLE_OLD_NAMES[role_name])
    return role


async def migrate_self_role_names(guild):
    # Rename only unique, existing roles. Never delete, merge or replace role IDs.
    roles = await guild.fetch_roles()
    for old, new in SELF_ROLE_RENAMES.items():
        old_roles = [role for role in roles if role.name == old]
        new_roles = [role for role in roles if role.name == new]
        if not old_roles:
            continue
        if len(old_roles) != 1 or new_roles:
            print(f"셀프 역할 이름 변경 보류 (중복): {old} -> {new}")
            continue
        role = old_roles[0]
        if role.managed or not guild.me or not guild.me.guild_permissions.manage_roles or role >= guild.me.top_role:
            print(f"셀프 역할 이름 변경 보류 (권한): {old}")
            continue
        try:
            await role.edit(name=new, reason="몽글랑 셀프 역할 이모지 통일")
            print(f"셀프 역할 이름 변경 완료: {old} -> {new}")
        except discord.HTTPException as e:
            print(f"셀프 역할 이름 변경 실패: {old} ({e.status})")


async def set_single_role(member, role_name, group):
    add_role = find_role(member.guild, role_name)
    if not add_role:
        return False, f"`{role_name}` 역할을 찾을 수 없습니다."

    remove_roles = [
        role
        for name in group
        if (role := find_role(member.guild, name))
        and role in member.roles
        and role.id != add_role.id
    ]
    if remove_roles:
        await member.remove_roles(*remove_roles)

    if add_role in member.roles:
        await member.remove_roles(add_role)
        return True, f"{add_role.mention} 역할을 해제했습니다."

    await member.add_roles(add_role)
    return True, f"{add_role.mention} 역할을 선택했습니다."


async def toggle_role(member, role_name):
    role = find_role(member.guild, role_name)
    if not role:
        return False, f"`{role_name}` 역할을 찾을 수 없습니다."

    if role in member.roles:
        await member.remove_roles(role)
        return True, f"{role.mention} 역할을 해제했습니다."

    await member.add_roles(role)
    return True, f"{role.mention} 역할을 선택했습니다."

# =========================
# Verification / roles
# =========================
class VerifyModal(discord.ui.Modal, title="몽글랑 길드원 인증 신청"):
    nickname = discord.ui.TextInput(label="닉네임 (서버 별명으로 적용됩니다)", placeholder="예: 하도앵", required=True, max_length=30)
    main_class = discord.ui.TextInput(label="본캐 직업", placeholder="예: 바드", required=True, max_length=30)
    combat_power = discord.ui.TextInput(label="전투력", placeholder="예: 2500", required=True, max_length=20)
    active_time = discord.ui.TextInput(label="주 활동 시간", placeholder="예: 평일 저녁 ~ 새벽", required=True, max_length=50)
    comment = discord.ui.TextInput(
        label="한마디",
        placeholder="예: 오래 재밌게 같이 하고 싶어요!",
        required=True,
        style=discord.TextStyle.paragraph,
        max_length=300,
    )

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        member = interaction.user

        member_role_id = get_guild_value(guild.id, "member_role_id")
        newbie_role_id = get_guild_value(guild.id, "newbie_role_id")
        guest_role_id = get_guild_value(guild.id, "guest_role_id")
        intro_channel_id = get_guild_value(guild.id, "intro_channel_id")
        selfrole_channel_id = get_guild_value(guild.id, "selfrole_channel_id")

        member_role = guild.get_role(member_role_id) if member_role_id else None
        newbie_role = guild.get_role(newbie_role_id) if newbie_role_id else None
        guest_role = guild.get_role(guest_role_id) if guest_role_id else None
        intro_channel = guild.get_channel(intro_channel_id) if intro_channel_id else None
        selfrole_channel = guild.get_channel(selfrole_channel_id) if selfrole_channel_id else None

        if not member_role:
            await interaction.response.send_message(
                "길드원 역할이 설정되지 않았습니다. 관리자에게 문의해주세요.", ephemeral=True
            )
            return

        nickname = self.nickname.value.strip()
        if not nickname:
            await interaction.response.send_message("공백을 제외한 닉네임을 입력해 주세요.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        await member.add_roles(member_role)
        remove_roles = []
        if newbie_role and newbie_role in member.roles:
            remove_roles.append(newbie_role)
        if guest_role and guest_role in member.roles:
            remove_roles.append(guest_role)
        if remove_roles:
            await member.remove_roles(*remove_roles)

        embed = discord.Embed(title="✨ 새로운 길드원이 합류했습니다!", color=discord.Color.gold())
        embed.add_field(name="닉네임", value=nickname, inline=True)
        embed.add_field(name="본캐 직업", value=self.main_class.value, inline=True)
        embed.add_field(name="전투력", value=self.combat_power.value, inline=True)
        embed.add_field(name="주 활동 시간", value=self.active_time.value, inline=False)
        embed.add_field(name="한마디", value=self.comment.value, inline=False)
        embed.set_footer(text="🎉 모두 따뜻하게 환영해주세요!")

        msg = "✅ 길드원 인증이 완료되었고 길드원 역할이 지급되었습니다."
        if intro_channel:
            try:
                await intro_channel.send(content=f"{member.mention} 님이 길드원 인증을 완료했습니다!", embed=embed)
                msg += "\n신입소개 채널에 자기소개가 등록되었습니다."
            except discord.HTTPException:
                msg += "\n⚠️ 자기소개를 등록하지 못했습니다. 운영진에게 알려 주세요."

        if member.nick != nickname:
            try:
                await member.edit(nick=nickname, reason="몽글랑 길드원 인증 닉네임 적용")
                msg += "\n서버 별명을 입력하신 닉네임으로 변경했습니다."
            except (discord.HTTPException, TimeoutError, aiohttp.ClientError, OSError):
                msg += "\n⚠️ 서버 별명을 변경하지 못했습니다. 재인증 없이 운영진에게 별명 변경을 요청해 주세요."

        if selfrole_channel:
            msg += f"\n\n🎭 다음으로 {selfrole_channel.mention} 에서 본인에게 맞는 셀프 역할을 선택해주세요."
        await interaction.followup.send(msg, ephemeral=True)


class VerifyView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="길드원 인증", emoji="🌱", style=discord.ButtonStyle.success, custom_id="guild_member_verify_button")
    async def guild_member_verify(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(VerifyModal())

    @discord.ui.button(label="손님 입장", emoji="🎫", style=discord.ButtonStyle.secondary, custom_id="guest_join_button")
    async def guest_join(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        member = interaction.user
        guest_role_id = get_guild_value(guild.id, "guest_role_id")
        newbie_role_id = get_guild_value(guild.id, "newbie_role_id")
        guest_role = guild.get_role(guest_role_id) if guest_role_id else None
        newbie_role = guild.get_role(newbie_role_id) if newbie_role_id else None

        if not guest_role:
            await interaction.response.send_message(
                "손님 역할이 설정되지 않았습니다. 관리자에게 문의해주세요.", ephemeral=True
            )
            return

        await member.add_roles(guest_role)
        if newbie_role and newbie_role in member.roles:
            await member.remove_roles(newbie_role)
        await interaction.response.send_message(
            f"🎫 손님 입장이 완료되었습니다!\n{guest_role.mention} 역할이 지급되었습니다.", ephemeral=True
        )


class SelfRoleView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="⚔️ 딜러", style=discord.ButtonStyle.primary, custom_id="role_dealer", row=0)
    async def role_dealer(self, interaction, button):
        _, msg = await set_single_role(interaction.user, "⚔️ 딜러", POSITION_ROLES)
        await interaction.response.send_message(msg, ephemeral=True)

    @discord.ui.button(label="🎵 서포터", style=discord.ButtonStyle.primary, custom_id="role_support", row=0)
    async def role_support(self, interaction, button):
        _, msg = await set_single_role(interaction.user, "🎵 서포터", POSITION_ROLES)
        await interaction.response.send_message(msg, ephemeral=True)

    @discord.ui.button(label="평일", emoji="📅", style=discord.ButtonStyle.secondary, custom_id="role_weekday", row=1)
    async def role_weekday(self, interaction, button):
        _, msg = await set_single_role(interaction.user, "📅 평일", DAY_ROLES + LEGACY_DAY_ROLES)
        await interaction.response.send_message(msg, ephemeral=True)

    @discord.ui.button(label="주말", emoji="🌴", style=discord.ButtonStyle.secondary, custom_id="role_weekend", row=1)
    async def role_weekend(self, interaction, button):
        _, msg = await set_single_role(interaction.user, "🌴 주말", DAY_ROLES + LEGACY_DAY_ROLES)
        await interaction.response.send_message(msg, ephemeral=True)

    @discord.ui.button(label="둘 다", emoji="🗓️", style=discord.ButtonStyle.secondary, custom_id="role_both_days", row=1)
    async def role_both_days(self, interaction, button):
        _, msg = await set_single_role(interaction.user, "🗓️ 둘 다", DAY_ROLES + LEGACY_DAY_ROLES)
        await interaction.response.send_message(msg, ephemeral=True)

    @discord.ui.button(label="빠른 클리어", emoji="⚡", style=discord.ButtonStyle.danger, custom_id="role_fast", row=2)
    async def role_fast(self, interaction, button):
        _, msg = await set_single_role(interaction.user, "⚡ 빠른 클리어", STYLE_ROLES + LEGACY_STYLE_ROLES)
        await interaction.response.send_message(msg, ephemeral=True)

    @discord.ui.button(label="여유로운 진행", emoji="🍃", style=discord.ButtonStyle.danger, custom_id="role_relaxed", row=2)
    async def role_relaxed(self, interaction, button):
        _, msg = await set_single_role(interaction.user, "🍃 여유로운 진행", STYLE_ROLES + LEGACY_STYLE_ROLES)
        await interaction.response.send_message(msg, ephemeral=True)

    @discord.ui.button(label="공대장 가능", emoji="📢", style=discord.ButtonStyle.success, custom_id="role_lead_raid", row=3)
    async def role_lead_raid(self, interaction, button):
        _, msg = await set_single_role(interaction.user, "📢 공대장 가능", SUPPORT_ROLES)
        await interaction.response.send_message(msg, ephemeral=True)

    @discord.ui.button(label="트라이 도우미", emoji="🐣", style=discord.ButtonStyle.success, custom_id="role_help_raid", row=3)
    async def role_help_raid(self, interaction, button):
        _, msg = await set_single_role(interaction.user, "🐣 트라이 도우미", SUPPORT_ROLES)
        await interaction.response.send_message(msg, ephemeral=True)

    @discord.ui.button(label="둘 다 가능", emoji="🤝", style=discord.ButtonStyle.success, custom_id="role_both_support", row=3)
    async def role_both_support(self, interaction, button):
        _, msg = await set_single_role(interaction.user, "🤝 둘 다 가능", SUPPORT_ROLES)
        await interaction.response.send_message(msg, ephemeral=True)


# =========================
# Roster registration
# =========================
class RosterRegisterSelect(discord.ui.Select):
    def __init__(self, characters):
        self.characters = characters[:25]
        options = [
            discord.SelectOption(
                label=c["CharacterName"],
                description=f"{c.get('CharacterClassName', '직업없음')} / Lv.{get_item_level(c)}",
            )
            for c in self.characters
        ]
        super().__init__(placeholder="등록할 캐릭터 선택", min_values=1, max_values=len(options), options=options)

    async def callback(self, interaction: discord.Interaction):
        selected = [c for c in self.characters if c["CharacterName"] in self.values]
        save_roster(interaction.user.id, selected)
        await interaction.response.send_message("✅ 캐릭터 등록 완료!", ephemeral=True)


class RosterRegisterView(discord.ui.View):
    def __init__(self, characters):
        super().__init__(timeout=180)
        self.add_item(RosterRegisterSelect(characters))

# =========================
# Suggestions
# =========================
def next_suggestion_number(guild_id):
    """
    서버별 건의 번호를 SQLite에 저장합니다.
    재시작/재배포 후에도 번호가 이어집니다.
    """
    cursor.execute(
        "INSERT OR IGNORE INTO suggestion_counters (guild_id, last_number) VALUES (?, 0)",
        (guild_id,),
    )
    cursor.execute(
        "UPDATE suggestion_counters SET last_number = last_number + 1 WHERE guild_id = ?",
        (guild_id,),
    )
    cursor.execute(
        "SELECT last_number FROM suggestion_counters WHERE guild_id = ?",
        (guild_id,),
    )
    number = cursor.fetchone()[0]
    conn.commit()
    return number


def save_suggestion(thread_id, guild_id, number, author_id, title, content, message_id=None):
    cursor.execute(
        """
        INSERT INTO suggestions (
            thread_id, guild_id, suggestion_number, author_id,
            title, content, status, message_id
        )
        VALUES (?, ?, ?, ?, ?, ?, 'open', ?)
        ON CONFLICT(thread_id) DO UPDATE SET
            guild_id=excluded.guild_id,
            suggestion_number=excluded.suggestion_number,
            author_id=excluded.author_id,
            title=excluded.title,
            content=excluded.content,
            message_id=excluded.message_id
        """,
        (thread_id, guild_id, number, author_id, title, content, message_id),
    )
    conn.commit()


def set_suggestion_message_id(thread_id, message_id):
    cursor.execute(
        "UPDATE suggestions SET message_id = ? WHERE thread_id = ?",
        (message_id, thread_id),
    )
    conn.commit()


def mark_suggestion_completed(thread_id):
    cursor.execute(
        "UPDATE suggestions SET status = 'completed' WHERE thread_id = ?",
        (thread_id,),
    )
    conn.commit()


def get_suggestion(thread_id):
    cursor.execute(
        """
        SELECT guild_id, suggestion_number, author_id, title, content, status, message_id
        FROM suggestions
        WHERE thread_id = ?
        """,
        (thread_id,),
    )
    row = cursor.fetchone()
    if not row:
        return None

    return {
        "guild_id": row[0],
        "number": row[1],
        "author_id": row[2],
        "title": row[3],
        "content": row[4],
        "status": row[5],
        "message_id": row[6],
    }


def get_open_suggestions():
    cursor.execute(
        """
        SELECT thread_id, message_id
        FROM suggestions
        WHERE status = 'open' AND message_id IS NOT NULL
        """
    )
    return cursor.fetchall()


def make_suggestion_embed(data, completed=False):
    status = "✅ 처리완료" if completed else "🟡 확인 대기"
    color = discord.Color.green() if completed else discord.Color.gold()

    embed = discord.Embed(
        title=f"💌 몽글랑 건의사항 #{data['number']:03d}",
        color=color,
    )
    embed.add_field(name="작성자", value=f"<@{data['author_id']}>", inline=True)
    embed.add_field(name="상태", value=status, inline=True)
    embed.add_field(name="제목", value=data["title"], inline=False)
    embed.add_field(name="건의 내용", value=data["content"], inline=False)

    if completed:
        embed.set_footer(text="이 건의는 처리 완료되어 잠금·보관되었습니다.")
    else:
        embed.set_footer(text="작성자와 운영진만 확인할 수 있는 비공개 건의입니다.")

    return embed


class SuggestionCompleteView(discord.ui.View):
    def __init__(self, thread_id):
        super().__init__(timeout=None)
        self.thread_id = thread_id
        self.complete_button.custom_id = f"suggestion_complete:{thread_id}"

    @discord.ui.button(
        label="✅ 처리완료",
        style=discord.ButtonStyle.success,
        custom_id="suggestion_complete",
    )
    async def complete_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        data = get_suggestion(self.thread_id)
        if not data:
            await interaction.response.send_message(
                "건의 정보를 찾을 수 없습니다.",
                ephemeral=True,
            )
            return

        if data["status"] == "completed":
            await interaction.response.send_message(
                "이미 처리 완료된 건의입니다.",
                ephemeral=True,
            )
            return

        staff_role_id = get_guild_value(interaction.guild.id, "suggestion_staff_role_id")
        staff_role = interaction.guild.get_role(staff_role_id) if staff_role_id else None

        is_staff = (
            interaction.user.guild_permissions.administrator
            or (staff_role is not None and staff_role in interaction.user.roles)
        )

        if not is_staff:
            await interaction.response.send_message(
                "운영진만 건의를 처리 완료할 수 있습니다.",
                ephemeral=True,
            )
            return

        mark_suggestion_completed(self.thread_id)
        completed_data = get_suggestion(self.thread_id)

        await interaction.response.edit_message(
            embed=make_suggestion_embed(completed_data, completed=True),
            view=None,
        )

        thread = interaction.channel
        if isinstance(thread, discord.Thread):
            try:
                await thread.edit(locked=True, archived=True)
            except discord.Forbidden:
                print(
                    f"건의 스레드 잠금/보관 실패 #{completed_data['number']:03d}: "
                    "봇의 스레드 관리 권한을 확인해주세요."
                )


class SuggestionModal(discord.ui.Modal, title="💌 몽글랑 건의사항 작성"):
    suggestion_title = discord.ui.TextInput(
        label="제목",
        placeholder="예: 레이드 운영 관련 건의",
        required=True,
        max_length=100,
    )
    suggestion_content = discord.ui.TextInput(
        label="내용",
        placeholder="건의 내용을 자유롭게 작성해주세요.",
        required=True,
        style=discord.TextStyle.paragraph,
        max_length=1500,
    )

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        channel_id = get_guild_value(guild.id, "suggestion_channel_id")
        staff_role_id = get_guild_value(guild.id, "suggestion_staff_role_id")

        channel = guild.get_channel(channel_id) if channel_id else None
        staff_role = guild.get_role(staff_role_id) if staff_role_id else None

        if not channel or not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message(
                "건의 채널이 설정되지 않았습니다. 관리자에게 문의해주세요.",
                ephemeral=True,
            )
            return

        if not staff_role:
            await interaction.response.send_message(
                "건의 운영진 역할이 설정되지 않았습니다. 관리자에게 문의해주세요.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        number = next_suggestion_number(guild.id)
        thread_name = f"건의-{number:03d}"

        try:
            thread = await channel.create_thread(
                name=thread_name,
                type=discord.ChannelType.private_thread,
                invitable=False,
                auto_archive_duration=1440,
                reason=f"몽글랑 건의사항 #{number:03d}",
            )
        except discord.Forbidden:
            await interaction.followup.send(
                "비공개 건의 스레드를 만들 수 없습니다.\n"
                "봇에 **비공개 스레드 만들기 / 스레드 관리** 권한이 있는지 확인해주세요.",
                ephemeral=True,
            )
            return
        except discord.HTTPException as e:
            print(f"건의 스레드 생성 실패: {e}")
            await interaction.followup.send(
                "건의 스레드 생성 중 오류가 발생했습니다.",
                ephemeral=True,
            )
            return

        # 작성자 초대
        try:
            await thread.add_user(interaction.user)
        except discord.HTTPException as e:
            print(f"건의 작성자 스레드 초대 실패: {e}")

        # 운영진 역할 보유자를 개별 초대
        for member in staff_role.members:
            if member.bot:
                continue
            try:
                await thread.add_user(member)
            except discord.HTTPException as e:
                print(f"운영진 스레드 초대 실패 {member.id}: {e}")

        data = {
            "guild_id": guild.id,
            "number": number,
            "author_id": interaction.user.id,
            "title": str(self.suggestion_title.value),
            "content": str(self.suggestion_content.value),
            "status": "open",
            "message_id": None,
        }

        # 먼저 저장해 둬야 버튼 동작 시 바로 조회할 수 있습니다.
        save_suggestion(
            thread.id,
            guild.id,
            number,
            interaction.user.id,
            data["title"],
            data["content"],
        )

        message = await thread.send(
            content=f"{interaction.user.mention} {staff_role.mention}",
            embed=make_suggestion_embed(data),
            view=SuggestionCompleteView(thread.id),
            allowed_mentions=discord.AllowedMentions(
                users=True,
                roles=True,
                everyone=False,
            ),
        )
        set_suggestion_message_id(thread.id, message.id)

        await interaction.followup.send(
            f"✅ 건의사항 **#{number:03d}**이 등록되었습니다.\n"
            f"{thread.mention} 에서 운영진과 대화하실 수 있습니다.",
            ephemeral=True,
        )


class SuggestionPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="💌 건의 작성하기",
        style=discord.ButtonStyle.primary,
        custom_id="suggestion_create",
    )
    async def create_suggestion(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel_id = get_guild_value(interaction.guild.id, "suggestion_channel_id")
        staff_role_id = get_guild_value(interaction.guild.id, "suggestion_staff_role_id")

        if not channel_id:
            await interaction.response.send_message(
                "건의 채널이 아직 설정되지 않았습니다.",
                ephemeral=True,
            )
            return

        if not staff_role_id:
            await interaction.response.send_message(
                "건의 운영진 역할이 아직 설정되지 않았습니다.",
                ephemeral=True,
            )
            return

        await interaction.response.send_modal(SuggestionModal())


def make_suggestion_panel_embed():
    embed = discord.Embed(
        title="💌 몽글랑 건의함",
        description=(
            "길드 운영이나 디스코드 이용 중 건의하고 싶은 내용을 자유롭게 남겨주세요.\n\n"
            "**작성한 건의는 작성자와 운영진만 확인할 수 있습니다.**\n"
            "아래 버튼을 눌러 제목과 내용을 작성해주세요."
        ),
        color=discord.Color.blurple(),
    )
    embed.set_footer(text="건의사항은 접수 순서대로 #001, #002 … 번호가 자동 부여됩니다.")
    return embed


# =========================
# Slash commands
# =========================

@bot.tree.command(name="건의채널설정")
@app_commands.checks.has_permissions(administrator=True)
async def 건의채널설정(interaction: discord.Interaction, channel: discord.TextChannel):
    set_guild_value(interaction.guild.id, "suggestion_channel_id", channel.id)
    set_guild_value(interaction.guild.id, "suggestion_panel_message_id", None)
    await interaction.response.send_message(
        f"✅ 건의 채널 설정 완료: {channel.mention}\n"
        "이 채널에는 길드원들이 볼 수 있는 건의 작성 패널을 두게 됩니다.",
        ephemeral=True,
    )


@bot.tree.command(name="건의운영진역할설정")
@app_commands.checks.has_permissions(administrator=True)
async def 건의운영진역할설정(interaction: discord.Interaction, role: discord.Role):
    set_guild_value(interaction.guild.id, "suggestion_staff_role_id", role.id)
    await interaction.response.send_message(
        f"✅ 건의 운영진 역할 설정 완료: {role.mention}\n"
        "이 역할을 가진 운영진이 비공개 건의를 열람하고 처리할 수 있습니다.",
        ephemeral=True,
    )


@bot.tree.command(name="건의패널생성")
@app_commands.checks.has_permissions(administrator=True)
async def 건의패널생성(interaction: discord.Interaction):
    channel_id = get_guild_value(interaction.guild.id, "suggestion_channel_id")
    staff_role_id = get_guild_value(interaction.guild.id, "suggestion_staff_role_id")

    channel = interaction.guild.get_channel(channel_id) if channel_id else None
    staff_role = interaction.guild.get_role(staff_role_id) if staff_role_id else None

    if not channel or not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message(
            "먼저 `/건의채널설정`을 해주세요.",
            ephemeral=True,
        )
        return

    if not staff_role:
        await interaction.response.send_message(
            "먼저 `/건의운영진역할설정`을 해주세요.",
            ephemeral=True,
        )
        return

    old_message_id = get_guild_value(interaction.guild.id, "suggestion_panel_message_id")
    if old_message_id:
        try:
            old_message = await channel.fetch_message(old_message_id)
            await old_message.edit(
                embed=make_suggestion_panel_embed(),
                view=SuggestionPanelView(),
            )
            await interaction.response.send_message(
                f"✅ 기존 건의 패널을 갱신했습니다: {channel.mention}",
                ephemeral=True,
            )
            return
        except (discord.NotFound, discord.Forbidden):
            pass

    message = await channel.send(
        embed=make_suggestion_panel_embed(),
        view=SuggestionPanelView(),
    )
    set_guild_value(interaction.guild.id, "suggestion_panel_message_id", message.id)

    await interaction.response.send_message(
        f"✅ 건의 패널 생성 완료: {channel.mention}",
        ephemeral=True,
    )


@bot.tree.command(name="인증채널설정")
@app_commands.checks.has_permissions(administrator=True)
async def 인증채널설정(interaction: discord.Interaction, channel: discord.TextChannel):
    set_guild_value(interaction.guild.id, "verify_channel_id", channel.id)
    await interaction.response.send_message(f"인증 채널 설정 완료: {channel.mention}", ephemeral=True)


@bot.tree.command(name="신입소개채널설정")
@app_commands.checks.has_permissions(administrator=True)
async def 신입소개채널설정(interaction: discord.Interaction, channel: discord.TextChannel):
    set_guild_value(interaction.guild.id, "intro_channel_id", channel.id)
    await interaction.response.send_message(f"신입소개 채널 설정 완료: {channel.mention}", ephemeral=True)


@bot.tree.command(name="셀프역할채널설정")
@app_commands.checks.has_permissions(administrator=True)
async def 셀프역할채널설정(interaction: discord.Interaction, channel: discord.TextChannel):
    set_guild_value(interaction.guild.id, "selfrole_channel_id", channel.id)
    await interaction.response.send_message(f"셀프역할 채널 설정 완료: {channel.mention}", ephemeral=True)


@bot.tree.command(name="길드원역할설정")
@app_commands.checks.has_permissions(administrator=True)
async def 길드원역할설정(interaction: discord.Interaction, role: discord.Role):
    set_guild_value(interaction.guild.id, "member_role_id", role.id)
    await interaction.response.send_message(f"길드원 역할 설정 완료: {role.mention}", ephemeral=True)


@bot.tree.command(name="신입역할설정")
@app_commands.checks.has_permissions(administrator=True)
async def 신입역할설정(interaction: discord.Interaction, role: discord.Role):
    set_guild_value(interaction.guild.id, "newbie_role_id", role.id)
    await interaction.response.send_message(f"신입 역할 설정 완료: {role.mention}", ephemeral=True)


@bot.tree.command(name="손님역할설정")
@app_commands.checks.has_permissions(administrator=True)
async def 손님역할설정(interaction: discord.Interaction, role: discord.Role):
    set_guild_value(interaction.guild.id, "guest_role_id", role.id)
    await interaction.response.send_message(f"손님 역할 설정 완료: {role.mention}", ephemeral=True)


@bot.tree.command(name="인증패널생성")
@app_commands.checks.has_permissions(administrator=True)
async def 인증패널생성(interaction: discord.Interaction):
    channel_id = get_guild_value(interaction.guild.id, "verify_channel_id")
    target_channel = interaction.guild.get_channel(channel_id) if channel_id else interaction.channel
    embed = discord.Embed(
        title="🌷 몽글랑 입장 안내",
        description=(
            "몽글랑에 오신 것을 환영합니다!\n\n"
            "서버 이용 목적에 맞는 버튼을 선택해 주세요.\n\n"
            "🌱 **길드원 인증**\n몽글랑 소속 길드원\n\n"
            "🎫 **손님 입장**\n외부 공대원, 지인 및 방문자\n\n"
            "※ 길드원 인증 시 작성한 소개는 신입소개 채널에 자동으로 등록됩니다."
        ),
        color=discord.Color(0xB99BD8),
    )
    await target_channel.send(embed=embed, view=VerifyView())
    await interaction.response.send_message(f"인증 패널 생성 완료: {target_channel.mention}", ephemeral=True)


@bot.tree.command(name="셀프역할패널생성")
@app_commands.checks.has_permissions(administrator=True)
async def 셀프역할패널생성(interaction: discord.Interaction):
    channel_id = get_guild_value(interaction.guild.id, "selfrole_channel_id")
    target_channel = interaction.guild.get_channel(channel_id) if channel_id else interaction.channel
    await interaction.response.defer(ephemeral=True)
    try:
        await migrate_self_role_names(interaction.guild)
    except discord.HTTPException:
        print("셀프 역할 이름 조회 실패")
    missing = [name for name in POSITION_ROLES + DAY_ROLES + STYLE_ROLES + SUPPORT_ROLES if not find_role(interaction.guild, name)]
    if missing:
        try:
            for name in missing:
                await interaction.guild.create_role(name=name, permissions=discord.Permissions.none(), reason="몽글랑 셀프 역할 패널")
        except discord.HTTPException:
            await interaction.followup.send("역할 생성 실패: 봇의 역할 관리 권한을 확인하거나 필요한 역할을 직접 생성해 주세요.", ephemeral=True)
            return
    embed = discord.Embed(
        title="🎭 몽글랑 셀프 역할 선택",
        description=(
            "아래 버튼을 눌러 본인에게 맞는 역할을 선택해주세요.\n\n"
            "⚔️ **포지션** — 단일 선택\n"
            "📅 **활동 요일** — 평일 / 주말 / 둘 다 (단일 선택)\n"
            "🔥 **레이드 성향** — 빠른 클리어 / 여유로운 진행 (단일 선택)\n"
            "🌱 **레이드 지원** — 공대장 가능 / 트라이 도우미 / 둘 다 가능 (단일 선택)\n"
            "※ 레이드 지원은 필수가 아닙니다. 해당되는 분만 자유롭게 선택해 주세요.\n"
            "※ 선택한 버튼을 다시 누르면 역할이 해제됩니다.\n"
            "※ 길드 레이드 참여 시 음성채널 및 마이크 사용은 필수입니다."
        ),
        color=discord.Color.blurple(),
    )
    await target_channel.send(embed=embed, view=SelfRoleView())
    await interaction.followup.send(f"셀프 역할 패널 생성 완료: {target_channel.mention}", ephemeral=True)


from raid_bridge import install
raid_loop = install(bot, conn)

# =========================
# Events
# =========================
@bot.event
async def on_member_join(member):
    newbie_role_id = get_guild_value(member.guild.id, "newbie_role_id")
    newbie_role = member.guild.get_role(newbie_role_id) if newbie_role_id else None
    if newbie_role:
        try:
            await member.add_roles(newbie_role)
        except discord.Forbidden:
            print("신입 역할 지급 실패: 봇 역할 순서/권한 확인 필요")


@bot.event
async def on_ready():
    bot.add_view(VerifyView())
    bot.add_view(SelfRoleView())
    bot.add_view(SuggestionPanelView())

    for thread_id, message_id in get_open_suggestions():
        try:
            bot.add_view(
                SuggestionCompleteView(thread_id),
                message_id=message_id,
            )
        except Exception as e:
            print(f"건의 처리 버튼 persistent view 등록 실패 {thread_id}: {e}")

    try:
        synced = await bot.tree.sync()
        print(f"슬래시 명령어 동기화 완료: {len(synced)}개")
    except Exception as e:
        print(e)

    guild = bot.get_guild(int(os.getenv("RAID_GUILD_ID") or "1427593769548775506"))
    if guild:
        try:
            await migrate_self_role_names(guild)
        except discord.HTTPException as e:
            print(f"셀프 역할 이름 조회 실패: {e.status}")

    if not raid_loop.is_running():
        raid_loop.start()
    print(f"{bot.user} 로그인 완료")


if not TOKEN:
    raise RuntimeError("TOKEN 환경변수가 설정되지 않았습니다.")

bot.run(TOKEN)
