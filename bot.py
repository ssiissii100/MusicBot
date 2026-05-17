import uuid
import asyncio
import os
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


# ============================================================
# YT-DLP / FFMPEG CONFIG
# ============================================================

# Für einzelne Songs:
# - noplaylist=True verhindert, dass ein Link oder Suchresultat mehrere Songs lädt.
# - ytsearch1 nimmt genau ein Suchresultat.
YTDL_SONG_OPTIONS = {
    "format": "bestaudio/best",
    "quiet": True,
    "noplaylist": True,
    "default_search": "ytsearch1",
    "extract_flat": False,
    "nocheckcertificate": True,
    "ignoreerrors": True,
}

# Für Playlists:
# - noplaylist=False erlaubt mehrere Einträge.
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
    """
    Extrahiert genau einen Song.
    Wird für /play und Spotify-Track-Links verwendet.
    """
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


async def create_songs_from_playlist(url: str, requested_by: str) -> list[Song]:
    loop = asyncio.get_running_loop()
    songs: list[Song] = []

    if is_spotify_url(url):
        if not is_spotify_playlist(url):
            raise RuntimeError("Für /play_playlist bitte einen Spotify-Playlist-Link verwenden.")

        queries = await loop.run_in_executor(None, spotify_playlist_to_search_queries, url)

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
    """
    Überspringt die komplette Playlist des aktuellen Songs.
    Entfernt alle weiteren Songs derselben Playlist aus der Queue
    und stoppt den aktuellen Song.
    """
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

    # +1 wegen aktuellem Song
    skipped_total = removed_from_queue + 1

    return True, skipped_total, playlist_name


def clear_queue(guild_id: int):
    queues[guild_id] = []
    now_playing[guild_id] = None
    history[guild_id] = []
    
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

    if current:
        embed.add_field(
            name="Jetzt",
            value=f"[{current.title}]({current.webpage_url})",
            inline=False,
        )

    if queue_items:
        queue_text = ""

        for index, song in enumerate(queue_items[:10], start=1):
            queue_text += f"`{index}.` [{song.title}]({song.webpage_url}) — {song.requested_by}\n"

        if len(queue_items) > 10:
            queue_text += f"\n...und {len(queue_items) - 10} weitere."

        embed.add_field(
            name="Nächste Songs",
            value=queue_text,
            inline=False,
        )
    else:
        embed.add_field(
            name="Nächste Songs",
            value="Die Queue ist leer.",
            inline=False,
        )

    return embed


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
        start_idle_timer(guild_id)
        return

    previous_song = now_playing.get(guild_id)

    if previous_song:
        history.setdefault(guild_id, [])
        history[guild_id].append(previous_song)

    cancel_idle_timer(guild_id)

    song = queue.pop(0)
    now_playing[guild_id] = song

    source = discord.FFmpegPCMAudio(
        source=song.stream_url,
        **FFMPEG_OPTIONS,
    )

    voice_client.play(
        source,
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
    await asyncio.sleep(300)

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
                await interaction.response.send_message(
                    f"Playlist übersprungen. {skipped_count} Song(s) entfernt.",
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

        embed = create_queue_embed(interaction.guild_id)
        await interaction.response.send_message(embed=embed)


# ============================================================
# EVENTS
# ============================================================

@client.event
async def on_ready():
    await tree.sync()
    print(f"Bot ist online als {client.user}")


# ============================================================
# COMMANDS
# ============================================================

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

            await interaction.followup.send(embed=embed)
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

        songs = await create_songs_from_playlist(url, interaction.user.display_name)

        playlist_id = str(uuid.uuid4())
        playlist_name = "Playlist"

        for song in songs:
            song.playlist_id = playlist_id
            song.playlist_name = playlist_name
            
        if not songs:
            await interaction.followup.send("Keine abspielbaren Songs gefunden.")
            return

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
                name="Playlist",
                value=f"{len(songs)} Song(s) hinzugefügt.",
                inline=False,
            )

            await interaction.followup.send(embed=embed, view=MusicControlView())
            return

        embed = discord.Embed(
            title="Playlist queued",
            description=f"{len(songs)} Song(s) wurden zur Queue hinzugefügt.",
            color=discord.Color.orange(),
        )

        if first_song.thumbnail:
            embed.set_thumbnail(url=first_song.thumbnail)

        await interaction.followup.send(embed=embed)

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
        await interaction.response.send_message(
            f"Playlist übersprungen. {skipped_count} Song(s) entfernt."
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

    embed = create_queue_embed(interaction.guild_id)
    await interaction.response.send_message(embed=embed)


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