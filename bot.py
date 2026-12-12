# bot.py

import asyncio
import json
import os
import uuid
from dataclasses import dataclass
from typing import Optional

import discord
from discord import app_commands, ButtonStyle
from dotenv import load_dotenv
import yt_dlp

import spotipy
from spotipy.oauth2 import SpotifyClientCredentials


# ============================================================
# ENV LADEN
# ============================================================

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
SPOTIFY_CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID")
SPOTIFY_CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET")


# ============================================================
# OWNER / SETTINGS
# ============================================================

OWNER_USER_ID = 0 #Your Discord User ID here
SETTINGS_FILE = "musicbot_settings.json"

DEFAULT_SETTINGS = {
    "volume": 70,
    "idle_disconnect_minutes": 5,
    "spotify_playlist_limit": 25,
    "show_queue_public": True,
}


def load_settings() -> dict:
    if not os.path.exists(SETTINGS_FILE):
        return {}

    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as file:
            return json.load(file)
    except Exception:
        return {}


def save_settings():
    with open(SETTINGS_FILE, "w", encoding="utf-8") as file:
        json.dump(guild_settings, file, indent=4, ensure_ascii=False)


guild_settings = load_settings()


def get_guild_settings(guild_id: int) -> dict:
    guild_key = str(guild_id)

    if guild_key not in guild_settings:
        guild_settings[guild_key] = DEFAULT_SETTINGS.copy()
        save_settings()

    settings = guild_settings[guild_key]

    for key, value in DEFAULT_SETTINGS.items():
        settings.setdefault(key, value)

    return settings


def update_guild_setting(guild_id: int, key: str, value):
    settings = get_guild_settings(guild_id)
    settings[key] = value
    save_settings()


def is_owner(user_id: int) -> bool:
    return user_id == OWNER_USER_ID


# ============================================================
# DISCORD CLIENT
# ============================================================

intents = discord.Intents.default()

client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


# ============================================================
# DATENMODELLE
# ============================================================

@dataclass
class Song:
    title: str
    webpage_url: str
    stream_url: str
    requested_by: str
    thumbnail: Optional[str] = None
    playlist_id: Optional[str] = None
    playlist_name: Optional[str] = None


queues: dict[int, list[Song]] = {}
now_playing: dict[int, Optional[Song]] = {}
history: dict[int, list[Song]] = {}
idle_tasks: dict[int, asyncio.Task] = {}
current_audio_sources: dict[int, discord.PCMVolumeTransformer] = {}


# ============================================================
# YT-DLP / FFMPEG CONFIG
# ============================================================

YTDL_SONG_OPTIONS = {
    "format": "bestaudio/best",
    "quiet": True,
    "noplaylist": True,
    "default_search": "ytsearch1",
    "extract_flat": False,
    "nocheckcertificate": True,
    "ignoreerrors": True,
}

YTDL_PLAYLIST_OPTIONS = {
    "format": "bestaudio/best",
    "quiet": True,
    "noplaylist": False,
    "default_search": "ytsearch",
    "extract_flat": False,
    "nocheckcertificate": True,
    "ignoreerrors": True,
}

FFMPEG_OPTIONS = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn",
}


# ============================================================
# SPOTIFY
# ============================================================

def get_spotify_client() -> Optional[spotipy.Spotify]:
    if not SPOTIFY_CLIENT_ID or not SPOTIFY_CLIENT_SECRET:
        return None

    auth_manager = SpotifyClientCredentials(
        client_id=SPOTIFY_CLIENT_ID,
        client_secret=SPOTIFY_CLIENT_SECRET,
    )

    return spotipy.Spotify(auth_manager=auth_manager)


spotify_client = get_spotify_client()


def is_spotify_url(url: str) -> bool:
    return "open.spotify.com" in url or url.startswith("spotify:")


def is_spotify_track(url: str) -> bool:
    return "/track/" in url or url.startswith("spotify:track:")


def is_spotify_playlist(url: str) -> bool:
    return "/playlist/" in url or url.startswith("spotify:playlist:")


def is_spotify_album(url: str) -> bool:
    return "/album/" in url or url.startswith("spotify:album:")


def spotify_track_to_search_query(url: str) -> str:
    if spotify_client is None:
        raise RuntimeError(
            "Spotify ist nicht konfiguriert. Prüfe SPOTIFY_CLIENT_ID und SPOTIFY_CLIENT_SECRET in deiner .env."
        )

    track = spotify_client.track(url)

    title = track["name"]
    artists = ", ".join(artist["name"] for artist in track["artists"])

    return f"{artists} - {title} official audio"


def spotify_playlist_to_search_queries(url: str, limit: int = 25) -> list[str]:
    if spotify_client is None:
        raise RuntimeError(
            "Spotify ist nicht konfiguriert. Prüfe SPOTIFY_CLIENT_ID und SPOTIFY_CLIENT_SECRET in deiner .env."
        )

    playlist_items = spotify_client.playlist_items(url, limit=limit)
    queries: list[str] = []

    for item in playlist_items.get("items", []):
        track = item.get("track")

        if not track:
            continue

        title = track["name"]
        artists = ", ".join(artist["name"] for artist in track["artists"])

        queries.append(f"{artists} - {title} official audio")

    return queries


# ============================================================
# SONG EXTRAKTION
# ============================================================

def extract_youtube_info(query_or_url: str) -> Song:
    with yt_dlp.YoutubeDL(YTDL_SONG_OPTIONS) as ytdl:
        info = ytdl.extract_info(query_or_url, download=False)

        if info is None:
            raise RuntimeError("Konnte keine Audio-Informationen finden.")

        if "entries" in info:
            entries = [entry for entry in info["entries"] if entry]

            if not entries:
                raise RuntimeError("Keine abspielbaren Einträge gefunden.")

            info = entries[0]

        title = info.get("title", "Unbekannter Titel")
        webpage_url = info.get("webpage_url") or info.get("original_url") or query_or_url
        stream_url = info.get("url")
        thumbnail = info.get("thumbnail")

        if not stream_url:
            raise RuntimeError("Konnte keine Stream-URL extrahieren.")

        return Song(
            title=title,
            webpage_url=webpage_url,
            stream_url=stream_url,
            requested_by="",
            thumbnail=thumbnail,
        )


async def create_song(url: str, requested_by: str) -> Song:
    loop = asyncio.get_running_loop()

    if is_spotify_url(url):
        if is_spotify_playlist(url):
            raise RuntimeError("Spotify-Playlists bitte mit /play_playlist hinzufügen.")

        if is_spotify_album(url):
            raise RuntimeError("Spotify-Alben werden aktuell nicht als einzelner Song unterstützt.")

        if not is_spotify_track(url):
            raise RuntimeError("Bitte einen gültigen Spotify-Track-Link verwenden.")

        query = await loop.run_in_executor(None, spotify_track_to_search_query, url)
        song = await loop.run_in_executor(None, extract_youtube_info, query)
    else:
        song = await loop.run_in_executor(None, extract_youtube_info, url)

    song.requested_by = requested_by
    return song


async def create_songs_from_playlist(
    url: str,
    requested_by: str,
    playlist_limit: int = 25,
) -> list[Song]:
    loop = asyncio.get_running_loop()
    songs: list[Song] = []

    if is_spotify_url(url):
        if not is_spotify_playlist(url):
            raise RuntimeError("Für /play_playlist bitte einen Spotify-Playlist-Link verwenden.")

        queries = await loop.run_in_executor(
            None,
            lambda: spotify_playlist_to_search_queries(url, playlist_limit),
        )

        for query in queries:
            try:
                song = await loop.run_in_executor(None, extract_youtube_info, query)
                song.requested_by = requested_by
                songs.append(song)
            except Exception as ex:
                print(f"Spotify-Playlist Song übersprungen: {ex}")
                continue

        return songs

    with yt_dlp.YoutubeDL(YTDL_PLAYLIST_OPTIONS) as ytdl:
        info = await loop.run_in_executor(
            None,
            lambda: ytdl.extract_info(url, download=False),
        )

    if not info:
        return songs

    if "entries" not in info:
        song = await create_song(url, requested_by)
        return [song]

    for entry in info["entries"]:
        if not entry:
            continue

        try:
            entry_url = entry.get("webpage_url") or entry.get("url")

            if not entry_url:
                continue

            song = await loop.run_in_executor(None, extract_youtube_info, entry_url)
            song.requested_by = requested_by
            songs.append(song)
        except Exception as ex:
            print(f"YouTube-Playlist Song übersprungen: {ex}")
            continue

    return songs


# ============================================================
# EMBEDS
# ============================================================

def create_song_embed(
    song: Song,
    title: str,
    color: discord.Color = discord.Color.orange(),
) -> discord.Embed:
    embed = discord.Embed(
        title=title,
        description=f"[{song.title}]({song.webpage_url})",
        color=color,
    )

    embed.add_field(
        name="Angefragt von",
        value=song.requested_by,
        inline=True,
    )

    if song.playlist_name:
        embed.add_field(
            name="Playlist",
            value=song.playlist_name,
            inline=True,
        )

    if song.thumbnail:
        embed.set_thumbnail(url=song.thumbnail)

    embed.set_footer(text="MusicBot")

    return embed


def create_queue_embed(guild_id: int) -> discord.Embed:
    current = now_playing.get(guild_id)
    queue_items = queues.get(guild_id, [])

    embed = discord.Embed(
        title="Queue",
        color=discord.Color.blurple(),
    )

    max_field_length = 1024
    max_song_length = 450
    max_displayed_songs = 10

    def text_length(value: str) -> int:
        return len(value.encode("utf-16-le")) // 2

    def format_song(song: Song) -> str:
        title = song.title[:150]
        playlist = (song.playlist_name or "")[:60]
        requested_by = song.requested_by[:60]

        playlist_text = f" `[{playlist}]`" if playlist else ""

        line = (
            f"[{title}]({song.webpage_url})"
            f"{playlist_text} — {requested_by}"
        )

        # Fall back to plain text if the link is too long.
        if text_length(line) > max_song_length:
            line = f"{title}{playlist_text} — {requested_by}"

        return line

    if current:
        embed.add_field(
            name="Jetzt",
            value=format_song(current),
            inline=False,
        )

    if queue_items:
        queue_text = ""
        field_name = "Nächste Songs"

        for index, song in enumerate(
            queue_items[:max_displayed_songs],
            start=1,
        ):
            line = f"`{index}.` {format_song(song)}\n"

            # Start a new field before exceeding Discord's limit.
            if text_length(queue_text + line) > max_field_length:
                embed.add_field(
                    name=field_name,
                    value=queue_text.rstrip(),
                    inline=False,
                )

                queue_text = ""
                field_name = "Nächste Songs (Fortsetzung)"

            queue_text += line

        if queue_text:
            embed.add_field(
                name=field_name,
                value=queue_text.rstrip(),
                inline=False,
            )

    else:
        embed.add_field(
            name="Nächste Songs",
            value="Die Queue ist leer.",
            inline=False,
        )

    remaining = max(0, len(queue_items) - max_displayed_songs)

    footer = f"{len(queue_items)} Song(s) in der Queue"

    if remaining:
        footer += f" • {remaining} weitere Songs"

    embed.set_footer(text=footer)

    return embed


def create_playlist_queued_embed(
    songs: list[Song],
    added_count: int,
    playlist_name: str,
) -> discord.Embed:
    first_song = songs[0]

    embed = discord.Embed(
        title="Playlist queued",
        description=f"{added_count} Song(s) wurden zur Queue hinzugefügt.",
        color=discord.Color.orange(),
    )

    embed.add_field(
        name="Playlist",
        value=playlist_name,
        inline=True,
    )

    embed.add_field(
        name="Erster Song",
        value=f"[{first_song.title}]({first_song.webpage_url})",
        inline=False,
    )

    if first_song.thumbnail:
        embed.set_thumbnail(url=first_song.thumbnail)

    embed.set_footer(text="MusicBot")

    return embed


def create_help_embed() -> discord.Embed:
    embed = discord.Embed(
        title="MusicBot Hilfe",
        description="Alle verfügbaren Commands und Buttons.",
        color=discord.Color.blurple(),
    )

    embed.add_field(
        name="/play",
        value="Spielt einen einzelnen YouTube-Link, Spotify-Track-Link oder Suchbegriff ab. Wenn bereits Musik läuft, wird der Song zur Queue hinzugefügt.",
        inline=False,
    )

    embed.add_field(
        name="/play_playlist",
        value="Fügt eine YouTube- oder Spotify-Playlist zur Queue hinzu.",
        inline=False,
    )

    embed.add_field(
        name="/skip",
        value="Überspringt nur den aktuellen Song. Die restliche Queue bleibt erhalten.",
        inline=False,
    )

    embed.add_field(
        name="/skip_playlist",
        value="Überspringt die komplette aktuelle Playlist. Alle weiteren Songs dieser Playlist werden aus der Queue entfernt.",
        inline=False,
    )

    embed.add_field(
        name="/pause",
        value="Pausiert die aktuelle Musik.",
        inline=False,
    )

    embed.add_field(
        name="/resume",
        value="Setzt die pausierte Musik fort.",
        inline=False,
    )

    embed.add_field(
        name="/queue",
        value="Zeigt den aktuellen Song und die nächsten Songs in der Queue.",
        inline=False,
    )

    embed.add_field(
        name="/nowplaying",
        value="Zeigt den aktuell laufenden Song mit Steuerungsbuttons.",
        inline=False,
    )

    embed.add_field(
        name="/settings",
        value="Öffnet das Settings-Menü. Nur der Bot-Owner darf diese Einstellungen ändern.",
        inline=False,
    )

    embed.add_field(
        name="/leave",
        value="Der Bot verlässt den Voice-Channel und leert die Queue.",
        inline=False,
    )

    embed.add_field(
        name="Buttons",
        value=(
            "`Pause` — pausiert oder setzt die Musik fort\n"
            "`Zurück` — spielt den vorherigen Song erneut\n"
            "`Skip Song` — überspringt nur den aktuellen Song\n"
            "`Skip Playlist` — überspringt die ganze aktuelle Playlist\n"
            "`Stop` — stoppt alles und leert die Queue\n"
            "`Queue` — zeigt die aktuelle Queue"
        ),
        inline=False,
    )

    embed.set_footer(text="MusicBot")

    return embed


def create_settings_embed(guild_id: int) -> discord.Embed:
    settings = get_guild_settings(guild_id)

    embed = discord.Embed(
        title="MusicBot Settings",
        description="Hier kannst du die wichtigsten Bot-Einstellungen ändern.",
        color=discord.Color.blurple(),
    )

    embed.add_field(
        name="Lautstärke",
        value=f"{settings.get('volume', 70)}%",
        inline=True,
    )

    embed.add_field(
        name="Auto-Disconnect",
        value=f"{settings.get('idle_disconnect_minutes', 5)} Minute(n)",
        inline=True,
    )

    embed.add_field(
        name="Spotify-Playlist Limit",
        value=f"{settings.get('spotify_playlist_limit', 25)} Song(s)",
        inline=True,
    )

    queue_public = settings.get("show_queue_public", True)

    embed.add_field(
        name="Queue-Anzeige",
        value="Öffentlich" if queue_public else "Privat",
        inline=True,
    )

    embed.set_footer(text="Nur der Bot-Owner darf diese Einstellungen ändern.")

    return embed


# ============================================================
# PLAYBACK HELPER
# ============================================================

def skip_current_song(guild_id: int) -> bool:
    guild = client.get_guild(guild_id)

    if guild is None:
        return False

    voice_client = guild.voice_client

    if voice_client is None or not voice_client.is_connected():
        return False

    if voice_client.is_playing() or voice_client.is_paused():
        voice_client.stop()
        return True

    return False


def skip_current_playlist(guild_id: int) -> tuple[bool, int, Optional[str]]:
    guild = client.get_guild(guild_id)

    if guild is None:
        return False, 0, None

    voice_client = guild.voice_client

    if voice_client is None or not voice_client.is_connected():
        return False, 0, None

    current_song = now_playing.get(guild_id)

    if current_song is None:
        return False, 0, None

    if not current_song.playlist_id:
        return False, 0, None

    playlist_id = current_song.playlist_id
    playlist_name = current_song.playlist_name

    queue = queues.get(guild_id, [])
    old_count = len(queue)

    queues[guild_id] = [
        song for song in queue
        if song.playlist_id != playlist_id
    ]

    removed_from_queue = old_count - len(queues[guild_id])

    if voice_client.is_playing() or voice_client.is_paused():
        voice_client.stop()

    skipped_total = removed_from_queue + 1

    return True, skipped_total, playlist_name


def clear_queue(guild_id: int):
    queues[guild_id] = []
    now_playing[guild_id] = None
    history[guild_id] = []


def apply_volume_to_current_song(guild_id: int):
    settings = get_guild_settings(guild_id)
    volume_percent = settings.get("volume", 70)

    current_source = current_audio_sources.get(guild_id)

    if current_source:
        current_source.volume = max(0, min(volume_percent, 200)) / 100


# ============================================================
# VOICE / PLAYBACK
# ============================================================

async def ensure_voice(interaction: discord.Interaction) -> discord.VoiceClient:
    if interaction.guild is None:
        raise RuntimeError("Dieser Command funktioniert nur auf einem Server.")

    if interaction.user.voice is None or interaction.user.voice.channel is None:
        raise RuntimeError("Du musst zuerst in einem Voice-Channel sein.")

    channel = interaction.user.voice.channel
    voice_client = interaction.guild.voice_client

    if voice_client is None:
        return await channel.connect()

    if voice_client.channel != channel:
        await voice_client.move_to(channel)

    return voice_client


def play_next(guild_id: int):
    guild = client.get_guild(guild_id)

    if guild is None:
        return

    voice_client = guild.voice_client

    if voice_client is None:
        return

    queue = queues.get(guild_id, [])

    if not queue:
        now_playing[guild_id] = None
        current_audio_sources.pop(guild_id, None)
        start_idle_timer(guild_id)
        return

    previous_song = now_playing.get(guild_id)

    if previous_song:
        history.setdefault(guild_id, [])
        history[guild_id].append(previous_song)

    cancel_idle_timer(guild_id)

    song = queue.pop(0)
    now_playing[guild_id] = song

    settings = get_guild_settings(guild_id)
    volume_percent = settings.get("volume", 70)
    volume = max(0, min(volume_percent, 200)) / 100

    ffmpeg_source = discord.FFmpegPCMAudio(
        source=song.stream_url,
        **FFMPEG_OPTIONS,
    )

    audio_source = discord.PCMVolumeTransformer(
        ffmpeg_source,
        volume=volume,
    )

    current_audio_sources[guild_id] = audio_source

    voice_client.play(
        audio_source,
        after=lambda error: asyncio.run_coroutine_threadsafe(
            after_song(guild_id, error),
            client.loop,
        ),
    )


async def after_song(guild_id: int, error: Optional[Exception]):
    if error:
        print(f"Playback error in guild {guild_id}: {error}")

    play_next(guild_id)


async def disconnect_after_idle(guild_id: int):
    settings = get_guild_settings(guild_id)
    idle_minutes = settings.get("idle_disconnect_minutes", 5)

    await asyncio.sleep(idle_minutes * 60)

    guild = client.get_guild(guild_id)

    if guild is None:
        return

    voice_client = guild.voice_client

    if voice_client is None or not voice_client.is_connected():
        return

    queue = queues.get(guild_id, [])
    current = now_playing.get(guild_id)

    if queue or current or voice_client.is_playing() or voice_client.is_paused():
        return

    queues[guild_id] = []
    now_playing[guild_id] = None
    history[guild_id] = []
    current_audio_sources.pop(guild_id, None)

    await voice_client.disconnect()
    print(f"Bot disconnected wegen Inaktivität in Guild {guild_id}")


def cancel_idle_timer(guild_id: int):
    task = idle_tasks.get(guild_id)

    if task and not task.done():
        task.cancel()

    idle_tasks.pop(guild_id, None)


def start_idle_timer(guild_id: int):
    cancel_idle_timer(guild_id)
    idle_tasks[guild_id] = asyncio.create_task(disconnect_after_idle(guild_id))


# ============================================================
# BUTTON VIEW
# ============================================================

class MusicControlView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Pause", emoji="⏸️", style=ButtonStyle.success)
    async def pause_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        voice_client = interaction.guild.voice_client if interaction.guild else None

        if voice_client and voice_client.is_playing():
            voice_client.pause()
            await interaction.response.send_message("Musik pausiert.", ephemeral=True)
            return

        if voice_client and voice_client.is_paused():
            voice_client.resume()
            await interaction.response.send_message("Musik läuft weiter.", ephemeral=True)
            return

        await interaction.response.send_message("Es läuft gerade keine Musik.", ephemeral=True)

    @discord.ui.button(label="Zurück", emoji="⬅️", style=ButtonStyle.secondary)
    async def back_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        if interaction.guild is None or interaction.guild_id is None:
            await interaction.response.send_message(
                "Dieser Button funktioniert nur auf einem Server.",
                ephemeral=True,
            )
            return

        guild_id = interaction.guild_id
        voice_client = interaction.guild.voice_client

        if voice_client is None or not voice_client.is_connected():
            await interaction.response.send_message(
                "Ich bin in keinem Voice-Channel.",
                ephemeral=True,
            )
            return

        previous_songs = history.get(guild_id, [])

        if not previous_songs:
            await interaction.response.send_message(
                "Es gibt keinen vorherigen Song.",
                ephemeral=True,
            )
            return

        current_song = now_playing.get(guild_id)
        previous_song = previous_songs.pop()

        if current_song:
            queues.setdefault(guild_id, [])
            queues[guild_id].insert(0, current_song)

        now_playing[guild_id] = None
        queues.setdefault(guild_id, [])
        queues[guild_id].insert(0, previous_song)

        voice_client.stop()

        embed = create_song_embed(
            previous_song,
            "Zurück zu",
            discord.Color.green(),
        )

        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="Skip Song", emoji="➡️", style=ButtonStyle.primary)
    async def skip_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "Dieser Button funktioniert nur auf einem Server.",
                ephemeral=True,
            )
            return

        skipped = skip_current_song(interaction.guild_id)

        if skipped:
            await interaction.response.send_message(
                "Song übersprungen.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            "Es läuft gerade kein Song.",
            ephemeral=True,
        )

    @discord.ui.button(label="Skip Playlist", emoji="⏭️", style=ButtonStyle.danger)
    async def skip_playlist_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "Dieser Button funktioniert nur auf einem Server.",
                ephemeral=True,
            )
            return

        skipped, skipped_count, playlist_name = skip_current_playlist(interaction.guild_id)

        if skipped:
            playlist_text = f" `{playlist_name}`" if playlist_name else ""

            await interaction.response.send_message(
                f"Playlist{playlist_text} übersprungen. {skipped_count} Song(s) entfernt.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            "Der aktuelle Song gehört zu keiner Playlist.",
            ephemeral=True,
        )

    @discord.ui.button(label="Stop", emoji="⏹️", style=ButtonStyle.danger)
    async def stop_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        if interaction.guild is None or interaction.guild_id is None:
            await interaction.response.send_message(
                "Dieser Button funktioniert nur auf einem Server.",
                ephemeral=True,
            )
            return

        guild_id = interaction.guild_id
        voice_client = interaction.guild.voice_client

        queues[guild_id] = []
        now_playing[guild_id] = None
        history[guild_id] = []
        current_audio_sources.pop(guild_id, None)
        start_idle_timer(guild_id)

        if voice_client:
            voice_client.stop()
            await interaction.response.send_message(
                "Musik gestoppt und Queue geleert.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            "Ich bin in keinem Voice-Channel.",
            ephemeral=True,
        )

    @discord.ui.button(label="Queue", emoji="📜", style=ButtonStyle.secondary)
    async def queue_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "Dieser Button funktioniert nur auf einem Server.",
                ephemeral=True,
            )
            return

        settings = get_guild_settings(interaction.guild_id)
        show_public = settings.get("show_queue_public", True)

        embed = create_queue_embed(interaction.guild_id)

        await interaction.response.send_message(
            embed=embed,
            ephemeral=not show_public,
        )


# ============================================================
# SETTINGS VIEW
# ============================================================

class SettingsView(discord.ui.View):
    def __init__(self, guild_id: int):
        super().__init__(timeout=120)
        self.guild_id = guild_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not is_owner(interaction.user.id):
            await interaction.response.send_message(
                "Du darfst diese Einstellungen nicht ändern.",
                ephemeral=True,
            )
            return False

        return True

    @discord.ui.select(
        placeholder="Bot-Lautstärke auswählen",
        min_values=1,
        max_values=1,
        options=[
            discord.SelectOption(label="0%", value="0", description="Stumm"),
            discord.SelectOption(label="25%", value="25", description="Sehr leise"),
            discord.SelectOption(label="50%", value="50", description="Leise"),
            discord.SelectOption(label="70%", value="70", description="Standard"),
            discord.SelectOption(label="100%", value="100", description="Normal"),
            discord.SelectOption(label="150%", value="150", description="Laut"),
            discord.SelectOption(label="200%", value="200", description="Sehr laut"),
        ],
    )
    async def volume_select(
        self,
        interaction: discord.Interaction,
        select: discord.ui.Select,
    ):
        volume = int(select.values[0])
        update_guild_setting(self.guild_id, "volume", volume)
        apply_volume_to_current_song(self.guild_id)

        await interaction.response.send_message(
            f"Bot-Lautstärke wurde auf {volume}% gesetzt.",
            ephemeral=True,
        )

    @discord.ui.select(
        placeholder="Auto-Disconnect Zeit auswählen",
        min_values=1,
        max_values=1,
        options=[
            discord.SelectOption(label="1 Minute", value="1"),
            discord.SelectOption(label="3 Minuten", value="3"),
            discord.SelectOption(label="5 Minuten", value="5"),
            discord.SelectOption(label="10 Minuten", value="10"),
            discord.SelectOption(label="15 Minuten", value="15"),
        ],
    )
    async def idle_select(
        self,
        interaction: discord.Interaction,
        select: discord.ui.Select,
    ):
        minutes = int(select.values[0])
        update_guild_setting(self.guild_id, "idle_disconnect_minutes", minutes)

        await interaction.response.send_message(
            f"Auto-Disconnect wurde auf {minutes} Minute(n) gesetzt.",
            ephemeral=True,
        )

    @discord.ui.select(
        placeholder="Spotify-Playlist Limit auswählen",
        min_values=1,
        max_values=1,
        options=[
            discord.SelectOption(label="10 Songs", value="10"),
            discord.SelectOption(label="25 Songs", value="25"),
            discord.SelectOption(label="50 Songs", value="50"),
            discord.SelectOption(label="75 Songs", value="75"),
            discord.SelectOption(label="100 Songs", value="100"),
        ],
    )
    async def playlist_limit_select(
        self,
        interaction: discord.Interaction,
        select: discord.ui.Select,
    ):
        limit = int(select.values[0])
        update_guild_setting(self.guild_id, "spotify_playlist_limit", limit)

        await interaction.response.send_message(
            f"Spotify-Playlist Limit wurde auf {limit} Song(s) gesetzt.",
            ephemeral=True,
        )

    @discord.ui.button(label="Queue öffentlich", emoji="🌍", style=ButtonStyle.secondary)
    async def queue_public_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        update_guild_setting(self.guild_id, "show_queue_public", True)

        await interaction.response.send_message(
            "Queue-Anzeige ist jetzt öffentlich.",
            ephemeral=True,
        )

    @discord.ui.button(label="Queue privat", emoji="🔒", style=ButtonStyle.secondary)
    async def queue_private_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        update_guild_setting(self.guild_id, "show_queue_public", False)

        await interaction.response.send_message(
            "Queue-Anzeige ist jetzt privat.",
            ephemeral=True,
        )


# ============================================================
# EVENTS
# ============================================================

# bot.py

@client.event
async def on_ready():
    try:
        synced = await tree.sync()
        print(f"{len(synced)} Slash-Command(s) synchronisiert.")
    except discord.errors.DiscordServerError as ex:
        print(f"Discord API aktuell nicht verfügbar. Slash-Command-Sync übersprungen: {ex}")
    except Exception as ex:
        print(f"Slash-Command-Sync fehlgeschlagen: {ex}")

    print(f"Bot ist online als {client.user}")


# ============================================================
# COMMANDS
# ============================================================

@tree.command(name="help", description="Zeigt alle MusicBot Commands und Buttons.")
async def help_command(interaction: discord.Interaction):
    embed = create_help_embed()
    await interaction.response.send_message(embed=embed)


@tree.command(name="settings", description="Öffnet das MusicBot Settings-Menü.")
async def settings_command(interaction: discord.Interaction):
    if interaction.guild_id is None:
        await interaction.response.send_message(
            "Dieser Command funktioniert nur auf einem Server.",
            ephemeral=True,
        )
        return

    if not is_owner(interaction.user.id):
        await interaction.response.send_message(
            "Du darfst die Bot-Einstellungen nicht ändern.",
            ephemeral=True,
        )
        return

    embed = create_settings_embed(interaction.guild_id)

    await interaction.response.send_message(
        embed=embed,
        view=SettingsView(interaction.guild_id),
        ephemeral=True,
    )


@tree.command(name="play", description="Spielt einen YouTube- oder Spotify-Link ab.")
@app_commands.describe(url="YouTube- oder Spotify-Track-URL")
async def play(interaction: discord.Interaction, url: str):
    await interaction.response.defer()

    try:
        voice_client = await ensure_voice(interaction)

        guild_id = interaction.guild_id

        if guild_id is None:
            await interaction.followup.send("Dieser Command funktioniert nur auf einem Server.")
            return

        song = await create_song(url, interaction.user.display_name)

        queues.setdefault(guild_id, [])
        now_playing.setdefault(guild_id, None)
        history.setdefault(guild_id, [])
        cancel_idle_timer(guild_id)

        if voice_client.is_playing() or voice_client.is_paused():
            queues[guild_id].append(song)
            position = len(queues[guild_id])

            embed = create_song_embed(
                song,
                f"Queued at position #{position}",
                discord.Color.orange(),
            )

            await interaction.followup.send(embed=embed, view=MusicControlView())
            return

        queues[guild_id].append(song)
        play_next(guild_id)

        embed = create_song_embed(
            song,
            "Now Playing",
            discord.Color.green(),
        )

        await interaction.followup.send(embed=embed, view=MusicControlView())

    except Exception as ex:
        await interaction.followup.send(f"Fehler: {ex}")


@tree.command(name="play_playlist", description="Fügt eine YouTube- oder Spotify-Playlist zur Queue hinzu.")
@app_commands.describe(url="YouTube- oder Spotify-Playlist-URL")
async def play_playlist(interaction: discord.Interaction, url: str):
    await interaction.response.defer()

    try:
        voice_client = await ensure_voice(interaction)

        guild_id = interaction.guild_id

        if guild_id is None:
            await interaction.followup.send("Dieser Command funktioniert nur auf einem Server.")
            return

        settings = get_guild_settings(guild_id)
        playlist_limit = settings.get("spotify_playlist_limit", 25)

        songs = await create_songs_from_playlist(
            url,
            interaction.user.display_name,
            playlist_limit=playlist_limit,
        )

        if not songs:
            await interaction.followup.send("Keine abspielbaren Songs gefunden.")
            return

        playlist_id = str(uuid.uuid4())
        playlist_name = "Playlist"

        for song in songs:
            song.playlist_id = playlist_id
            song.playlist_name = playlist_name

        queues.setdefault(guild_id, [])
        now_playing.setdefault(guild_id, None)
        history.setdefault(guild_id, [])
        cancel_idle_timer(guild_id)

        was_empty = not voice_client.is_playing() and not voice_client.is_paused()

        queues[guild_id].extend(songs)

        first_song = songs[0]

        if was_empty:
            play_next(guild_id)

            embed = create_song_embed(
                first_song,
                "Now Playing",
                discord.Color.green(),
            )

            embed.add_field(
                name="Playlist hinzugefügt",
                value=f"{len(songs)} Song(s) hinzugefügt.",
                inline=False,
            )

            await interaction.followup.send(embed=embed, view=MusicControlView())
            return

        embed = create_playlist_queued_embed(
            songs=songs,
            added_count=len(songs),
            playlist_name=playlist_name,
        )

        await interaction.followup.send(embed=embed, view=MusicControlView())

    except Exception as ex:
        await interaction.followup.send(f"Fehler: {ex}")


@tree.command(name="skip", description="Überspringt den aktuellen Song.")
async def skip(interaction: discord.Interaction):
    if interaction.guild_id is None:
        await interaction.response.send_message("Dieser Command funktioniert nur auf einem Server.")
        return

    skipped = skip_current_song(interaction.guild_id)

    if skipped:
        await interaction.response.send_message("Song übersprungen.")
        return

    await interaction.response.send_message("Es läuft gerade kein Song.")


@tree.command(name="skip_playlist", description="Überspringt die komplette aktuelle Playlist.")
async def skip_playlist(interaction: discord.Interaction):
    if interaction.guild_id is None:
        await interaction.response.send_message("Dieser Command funktioniert nur auf einem Server.")
        return

    skipped, skipped_count, playlist_name = skip_current_playlist(interaction.guild_id)

    if skipped:
        playlist_text = f" `{playlist_name}`" if playlist_name else ""

        await interaction.response.send_message(
            f"Playlist{playlist_text} übersprungen. {skipped_count} Song(s) entfernt."
        )
        return

    await interaction.response.send_message(
        "Der aktuelle Song gehört zu keiner Playlist."
    )


@tree.command(name="pause", description="Pausiert die Musik.")
async def pause(interaction: discord.Interaction):
    voice_client = interaction.guild.voice_client if interaction.guild else None

    if voice_client and voice_client.is_playing():
        voice_client.pause()
        await interaction.response.send_message("Musik pausiert.")
        return

    await interaction.response.send_message("Es läuft gerade keine Musik.")


@tree.command(name="resume", description="Setzt die Musik fort.")
async def resume(interaction: discord.Interaction):
    voice_client = interaction.guild.voice_client if interaction.guild else None

    if voice_client and voice_client.is_paused():
        voice_client.resume()
        await interaction.response.send_message("Musik läuft weiter.")
        return

    await interaction.response.send_message("Die Musik ist nicht pausiert.")


@tree.command(name="queue", description="Zeigt die aktuelle Queue.")
async def queue(interaction: discord.Interaction):
    if interaction.guild_id is None:
        await interaction.response.send_message("Dieser Command funktioniert nur auf einem Server.")
        return

    settings = get_guild_settings(interaction.guild_id)
    show_public = settings.get("show_queue_public", True)

    embed = create_queue_embed(interaction.guild_id)

    await interaction.response.send_message(
        embed=embed,
        view=MusicControlView(),
        ephemeral=not show_public,
    )


@tree.command(name="nowplaying", description="Zeigt den aktuellen Song.")
async def nowplaying(interaction: discord.Interaction):
    if interaction.guild_id is None:
        await interaction.response.send_message("Dieser Command funktioniert nur auf einem Server.")
        return

    current = now_playing.get(interaction.guild_id)

    if not current:
        await interaction.response.send_message("Es läuft gerade kein Song.")
        return

    embed = create_song_embed(
        current,
        "Now Playing",
        discord.Color.green(),
    )

    await interaction.response.send_message(embed=embed, view=MusicControlView())


@tree.command(name="leave", description="Verlässt den Voice-Channel und leert die Queue.")
async def leave(interaction: discord.Interaction):
    if interaction.guild is None or interaction.guild_id is None:
        await interaction.response.send_message("Dieser Command funktioniert nur auf einem Server.")
        return

    voice_client = interaction.guild.voice_client
    guild_id = interaction.guild_id

    queues[guild_id] = []
    now_playing[guild_id] = None
    history[guild_id] = []
    current_audio_sources.pop(guild_id, None)
    cancel_idle_timer(guild_id)

    if voice_client:
        await voice_client.disconnect()

        embed = discord.Embed(
            title="Disconnected",
            description="Voice-Channel verlassen und Queue geleert.",
            color=discord.Color.red(),
        )

        await interaction.response.send_message(embed=embed)
        return

    await interaction.response.send_message("Ich bin in keinem Voice-Channel.")


# ============================================================
# START
# ============================================================

if not DISCORD_TOKEN:
    raise RuntimeError("DISCORD_TOKEN fehlt in deiner .env Datei.")

client.run(DISCORD_TOKEN)