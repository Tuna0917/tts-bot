import os
import re
import asyncio
import tempfile
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands
import edge_tts
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")

# ── 인텐트: 메시지 내용/음성 상태 필요 ─────────────────────────────
intents = discord.Intents.default()
intents.message_content = True
intents.guilds = True
intents.members = True
intents.messages = True
intents.voice_states = True

bot = commands.Bot(command_prefix="!", intents=intents)


# ── 간단 설정(길드별) ────────────────────────────────────────────
class GuildConfig:
    def __init__(self):
        self.auto_tts_enabled: bool = True  # 자동 읽기 on/off
        self.only_designated_channel: bool = False  # 특정 채널에서만 읽기
        self.designated_text_channel_id: Optional[int] = None
        self.max_chars: int = 400  # 한 메시지 최대 길이


guild_cfg: dict[int, GuildConfig] = {}


def cfg(gid: int) -> GuildConfig:
    if gid not in guild_cfg:
        guild_cfg[gid] = GuildConfig()
    return guild_cfg[gid]


# ── 음성 상태/재생 큐 ────────────────────────────────────────────
class VoiceState:
    def __init__(self):
        self.vc: Optional[discord.VoiceClient] = None
        self.queue: asyncio.Queue[str] = asyncio.Queue()


voice_states: dict[int, VoiceState] = {}


def get_vs(guild_id: int) -> VoiceState:
    if guild_id not in voice_states:
        voice_states[guild_id] = VoiceState()
    return voice_states[guild_id]


async def tts_to_file(
    text: str, voice: str = "ko-KR-SunHiNeural", rate: str = "+0%", volume: str = "+0%"
) -> str:
    communicate = edge_tts.Communicate(text, voice=voice, rate=rate, volume=volume)
    fd, path = tempfile.mkstemp(suffix=".mp3")
    os.close(fd)
    await communicate.save(path)
    return path


async def play_worker(guild_id: int):
    vs = get_vs(guild_id)
    while True:
        path = await vs.queue.get()
        if vs.vc is None or not vs.vc.is_connected():
            try:
                os.remove(path)
            except Exception:
                pass
            break

        audio = discord.FFmpegPCMAudio(source=path)
        vs.vc.play(audio)
        while vs.vc.is_playing():
            await asyncio.sleep(0.2)

        try:
            os.remove(path)
        except Exception:
            pass
        vs.queue.task_done()


# ── 유틸: 읽기전 필터링(멘션 폭주/링크/이모지 과다 등 가볍게 정리) ─────────
MENTION_RE = re.compile(r"<@!?(\d+)>")
ROLE_MENTION_RE = re.compile(r"<@&(\d+)>")
CHANNEL_MENTION_RE = re.compile(r"<#(\d+)>")
URL_RE = re.compile(r"https?://\S+")

KOR_REPLACE = [
    ("ㅇㅈ", "인정"),
    ("ㅇㅋ", "오키"),
    ("ㅋㅋ", "키키"),
    ("ㅇㅇ", "이응이응"),
    ("ㄹㅇ", "리얼"),
    ("ㄹㅈㄷ", "레전드"),
]


def sanitize_text(s: str, max_len: int) -> str:
    s = s.strip()
    s = URL_RE.sub(" 링크 ", s)
    s = MENTION_RE.sub(" 멘션 ", s)
    s = ROLE_MENTION_RE.sub(" 역할 멘션 ", s)
    s = CHANNEL_MENTION_RE.sub(" 채널 참조 ", s)
    # 디스코드 마크다운 가볍게 정리
    s = s.replace("**", "").replace("__", "").replace("~~", "").replace("*", "")
    for o, r in KOR_REPLACE:
        s = s.replace(o, r)
    if len(s) > max_len:
        s = s[:max_len] + "…"
    return s


# ── 봇 준비 ─────────────────────────────────────────────────────
@bot.event
async def on_ready():
    try:
        await bot.tree.sync()
    except Exception as e:
        print("Slash 명령 동기화 실패:", e)
    print(f"로그인: {bot.user} (ID: {bot.user.id})")


# ── 수동 제어(참고): join/leave/say ─────────────────────────────
@bot.tree.command(name="join", description="내가 있는 음성 채널로 봇을 부릅니다.")
async def join(interaction: discord.Interaction):
    if not isinstance(interaction.user, discord.Member):
        return await interaction.response.send_message(
            "길드 멤버만 사용할 수 있습니다.", ephemeral=True
        )
    if not interaction.user.voice or not interaction.user.voice.channel:
        return await interaction.response.send_message(
            "먼저 음성 채널에 들어가 주세요!", ephemeral=True
        )

    channel = interaction.user.voice.channel
    vs = get_vs(interaction.guild_id)
    if vs.vc and vs.vc.is_connected():
        await vs.vc.move_to(channel)
    else:
        vs.vc = await channel.connect()
        bot.loop.create_task(play_worker(interaction.guild_id))

    await interaction.response.send_message(f"접속: **{channel.name}**")


@bot.tree.command(name="leave", description="봇을 음성 채널에서 내보냅니다.")
async def leave(interaction: discord.Interaction):
    vs = get_vs(interaction.guild_id)
    if vs.vc and vs.vc.is_connected():
        await vs.vc.disconnect(force=True)
        vs.vc = None
        await interaction.response.send_message("나갔어요!")
    else:
        await interaction.response.send_message(
            "이미 음성 채널에 없어요.", ephemeral=True
        )


@bot.tree.command(name="autotts", description="자동 읽기 기능을 설정합니다.")
@app_commands.describe(
    mode="enable/disable", channel="특정 텍스트 채널에서만 읽고 싶으면 채널을 선택"
)
async def autotts(
    interaction: discord.Interaction,
    mode: str,
    channel: Optional[discord.TextChannel] = None,
):
    if interaction.guild_id is None:
        return await interaction.response.send_message(
            "DM에서는 사용할 수 없습니다.", ephemeral=True
        )

    c = cfg(interaction.guild_id)
    mode = mode.lower()
    if mode not in ("enable", "disable"):
        return await interaction.response.send_message(
            "mode는 enable 또는 disable 중 하나여야 합니다.", ephemeral=True
        )

    if mode == "enable":
        c.auto_tts_enabled = True
        if channel:
            c.only_designated_channel = True
            c.designated_text_channel_id = channel.id
            await interaction.response.send_message(
                f"자동 읽기: **ON**, 채널 제한: <#{channel.id}>", ephemeral=True
            )
        else:
            c.only_designated_channel = False
            c.designated_text_channel_id = None
            await interaction.response.send_message(
                "자동 읽기: **ON**, 채널 제한 없음", ephemeral=True
            )
    else:
        c.auto_tts_enabled = False
        await interaction.response.send_message("자동 읽기: **OFF**", ephemeral=True)


# ── 핵심: 자동 감지 & 자동 읽기 ──────────────────────────────────
@bot.event
async def on_message(message: discord.Message):
    # 봇/웹훅/DM/시스템 메시지 무시
    if message.author.bot or not message.guild:
        return
    await bot.process_commands(message)  # 접두사 명령 사용 시 필요(슬래시는 별도)

    g = message.guild
    c = cfg(g.id)
    if not c.auto_tts_enabled:
        return

    # 채널 제한 옵션 체크
    if (
        c.only_designated_channel
        and c.designated_text_channel_id
        and message.channel.id != c.designated_text_channel_id
    ):
        return

    author = message.author
    if not isinstance(author, discord.Member):
        return

    # 작성자가 현재 참여 중인 음성 채널 가져오기
    voice_state = author.voice
    if not voice_state or not voice_state.channel:
        return  # 음성 채널에 없는 사용자의 메시지는 무시

    if voice_state.channel.id != message.channel.id:
        return  # 다른 채널에 작성한 메시지도 무시

    # 봇이 아직 음성 채널에 없으면 자동 입장(같은 채널로)
    vs = get_vs(g.id)
    if not vs.vc or not vs.vc.is_connected():
        try:
            vs.vc = await voice_state.channel.connect()
            bot.loop.create_task(play_worker(g.id))
        except discord.ClientException:
            pass  # 이미 연결 시도 중 등
        except Exception:
            return

    # 만약 다른 채널에 붙어 있으면 이동
    if vs.vc and vs.vc.channel and vs.vc.channel.id != voice_state.channel.id:
        try:
            await vs.vc.move_to(voice_state.channel)
        except Exception:
            return

    # 시스템/명령성 메시지는 건너뛰기(원하면 규칙 바꿔도 됨)
    content = message.content or ""
    if content.startswith(("/", "!", ".", "<")):  # 명령어류는 기본 제외
        return
    if not content.strip():
        return

    # 봇이 입장한 채널과 다른 채널에서 작성한 메시지 무시
    if vs.vc.channel.id != message.channel.id:
        return

    # 가벼운 필터링 & 길이 제한
    text = sanitize_text(content, c.max_chars)

    # 작성자 이름 접두로 읽고 싶다면 아래 주석 해제
    # prefix = f"{author.display_name} 님: "
    # text = prefix + text

    try:
        path = await tts_to_file(
            text, voice="ko-KR-SunHiNeural", rate="+0%", volume="+0%"
        )
        await vs.queue.put(path)
    except Exception:
        pass  # 생성 실패는 조용히 무시(로그 추가 권장)


bot.run(TOKEN)
