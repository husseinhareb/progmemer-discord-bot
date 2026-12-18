import discord
from discord.ext import commands
from discord import app_commands
from yt_dlp import YoutubeDL
import aiohttp
import asyncio
import io
import random
import re
import sys
import logging
import subprocess
from urllib.parse import quote
from PIL import Image, ImageDraw, ImageFont

# Setup logging
logger = logging.getLogger(__name__)


def format_duration(seconds):
    """Convert a duration in seconds to a M:SS or H:MM:SS string."""
    if seconds is None:  # 0 is a real position ("0:00") on the progress bar
        return "Unknown"
    seconds = int(seconds)
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def extract_artist_and_song(title):
    logger.debug(f"extract_artist_and_song: Original Title: {title}")
    
    # Define regex patterns for common YouTube title formats
    patterns = [
        r'^(.*?)\s*-\s*(.*?)$',  # "Artist - Song"
        r'^(.*?)\s*–\s*(.*?)$',  # "Artist – Song" (different dash)
        r'^(.*?)\s*:\s*(.*?)$',  # "Artist : Song"
        r'\"(.*?)\"\s*by\s*(.*?)$',  # '"Song" by Artist' -> swap: artist=group2, song=group1
        r'^(.*?)\s*\"(.*?)\"$',  # 'Artist "Song"'
        r'^(.*?)\s*\((.*?)\)$',  # "Artist (Song)"
    ]
    
    # Words to ignore in the title
    ignore_words = [
        "slowed", "sped up", "lyrics", "official", "audio", "video", "music video",
        "remix", "cover", "live", "HD", "HQ"
    ]
    
    # Remove ignore words from the title
    clean_title = title
    for word in ignore_words:
        clean_title = re.sub(rf'\b{word}\b', '', clean_title, flags=re.IGNORECASE)
    
    clean_title = ' '.join(clean_title.split())  # Trim extra spaces
    logger.debug(f"extract_artist_and_song: Cleaned Title: {clean_title}")

    # Try each pattern
    for pattern in patterns:
        match = re.match(pattern, clean_title)
        if match:
            # drop leftovers like "( )" from "(Official Video)" or "[4K]" that break the lyrics lookup
            first, second = (re.sub(r'\s*[\(\[][^\)\]]*[\)\]]', '', g) for g in match.groups())
            # Handle special case: '"Song" by Artist' pattern returns (song, artist)
            # Need to swap them - detect by checking if 'by' is in the pattern
            if 'by' in pattern:
                logger.debug(f"extract_artist_and_song: 'by' pattern matched, swapping: artist={second.strip()}, song={first.strip()}")
                return second.strip(), first.strip()
            logger.debug(f"extract_artist_and_song: Matched pattern '{pattern}', artist={first.strip()}, song={second.strip()}")
            return first.strip(), second.strip()

    logger.debug("extract_artist_and_song: No pattern matched, returning None, None")
    return None, None


class YTDLPAudio(discord.FFmpegPCMAudio):
    """Audio that yt-dlp downloads and pipes into ffmpeg.

    YouTube answers 403 when ffmpeg opens a stream URL in one request; yt-dlp's own downloader
    fetches it the way YouTube currently requires (in chunks), and is fixed by yt-dlp updates.
    """

    def __init__(self, url: str):
        self.frames_read = 0
        # '--' so a URL can never be read as a yt-dlp option
        self._ytdlp = subprocess.Popen(
            [sys.executable, '-m', 'yt_dlp', '--quiet', '--no-warnings', '--no-playlist',
             '-f', 'bestaudio/best', '-o', '-', '--', url],
            stdout=subprocess.PIPE,
        )
        super().__init__(self._ytdlp.stdout, pipe=True, options='-vn')

    def read(self):
        # the player reads one 20 ms frame at a time, only while playing: an exact playback clock
        self.frames_read += 1
        return super().read()

    def _pipe_writer(self, source):
        # shortcut: overrides a private discord.py method, recheck on discord.py upgrades.
        # Its writer thread wakes after cleanup() cleared the process and dies with AttributeError,
        # a harmless race that would print a traceback on every skip/stop.
        try:
            super()._pipe_writer(source)
        except AttributeError:
            pass

    def cleanup(self):
        super().cleanup()
        # on skip/stop nobody reads the pipe anymore and yt-dlp would block on it forever
        self._ytdlp.kill()
        self._ytdlp.wait()


class GuildMusicState:
    """Per-guild music state to handle multiple servers properly."""
    def __init__(self):
        self.is_playing = False
        self.is_paused = False
        self.music_queue = []
        self.current_song = None
        self.vc = None
        self.leave_timers = {}  # reason -> asyncio.Task, see MusicCog._leave_later
        self.volume = 1.0
        self.text_channel = None  # where /play was used; song cards are posted there
        self.card = None  # the NowPlayingCard on screen, the only one whose buttons work
        self.progress_task = None  # re-renders the card's progress bar while it is on screen
        self.loop = 'off'  # one of LOOP_MODES
        self.history = []  # finished songs, newest last, for Previous
        self.transition = None  # why the current song is ending: None (it finished), 'skip' or 'previous'

    def end_session(self):
        """Forget playback (stop, or the bot left voice); volume is kept."""
        self.is_playing = False
        self.is_paused = False
        self.music_queue.clear()
        self.current_song = None
        self.history.clear()
        self.loop = 'off'
        self.transition = None

    def finish_song(self, frames_played: int):
        """Loop/Previous bookkeeping for the song that just ended, before the next one is popped."""
        finished, reason = self.current_song, self.transition
        self.transition = None
        # under 1 s played means it failed to load: looping it would retry it forever
        if finished is None or reason == 'previous' or frames_played < 50:
            return
        if self.loop == 'song' and reason != 'skip':
            self.music_queue.insert(0, finished)
            return
        self.history.append(finished)
        del self.history[:-HISTORY_SIZE]
        if self.loop == 'queue':
            self.music_queue.append(finished)

    def go_back(self):
        """Queue the previous song to play now and the current one right after it. False if there is none."""
        if not self.history:
            return False
        prev = self.history.pop()
        if self.loop == 'queue' and self.music_queue and self.music_queue[-1] is prev:
            self.music_queue.pop()  # queue loop re-added it at the end; it plays now instead
        self.music_queue.insert(0, prev)
        if self.current_song is not None:
            self.music_queue.insert(1, self.current_song)
        self.transition = 'previous'
        return True


LOOP_MODES = ('off', 'song', 'queue')
HISTORY_SIZE = 50
IDLE_LEAVE_SECONDS = 300
ALONE_LEAVE_SECONDS = 60


def _is_idle(vc):
    return not (vc.is_playing() or vc.is_paused())


def _is_alone(vc):
    return all(m.bot for m in vc.channel.members)


# Discord allows roughly 5 edits per 5 s per channel; every 5 s leaves room for the bot's other replies
PROGRESS_UPDATE_SECONDS = 5
_TRACK, _FILL, _KNOB_EDGE, _TEXT = (78, 80, 88, 255), (155, 89, 182, 255), (240, 240, 245, 255), (220, 221, 222, 255)
_PROGRESS_FONT = ImageFont.load_default(size=30)


def elapsed_seconds(state):
    """Playback position of the current song, from the frames the player has read (0 when idle)."""
    audio = getattr(getattr(state.vc, 'source', None), 'original', None)
    return getattr(audio, 'frames_read', 0) * 0.02


def render_progress(elapsed, total):
    """A media-player style slider (track, filled part, knob, times below) as a transparent PNG."""
    width, height, pad, y, r = 1000, 100, 24, 30, 7
    frac = min(max(elapsed / total, 0.0), 1.0)
    x = pad + frac * (width - 2 * pad)
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((pad, y - r, width - pad, y + r), radius=r, fill=_TRACK)
    draw.rounded_rectangle((pad, y - r, max(x, pad + 2 * r), y + r), radius=r, fill=_FILL)
    draw.ellipse((x - 17, y - 17, x + 17, y + 17), fill=_FILL, outline=_KNOB_EDGE, width=4)
    draw.text((pad, height - 6), format_duration(int(elapsed)), font=_PROGRESS_FONT, fill=_TEXT, anchor="ls")
    draw.text((width - pad, height - 6), format_duration(int(total)), font=_PROGRESS_FONT, fill=_TEXT, anchor="rs")
    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    return discord.File(buf, filename="progress.png")


class MusicCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.guild_states = {}  # Dictionary to store per-guild state
        logger.info("MusicCog initialized")

    def get_guild_state(self, guild_id: int) -> GuildMusicState:
        """Get or create the music state for a guild."""
        if guild_id not in self.guild_states:
            self.guild_states[guild_id] = GuildMusicState()
        return self.guild_states[guild_id]

    @commands.Cog.listener()
    async def on_guild_remove(self, guild):
        """Clean up guild state when bot leaves a server."""
        if guild.id in self.guild_states:
            state = self.guild_states[guild.id]
            if state.vc and state.vc.is_connected():
                await state.vc.disconnect()
            await self._retire_card(state)  # stops its progress updates
            del self.guild_states[guild.id]
            logger.info(f"Cleaned up music state for guild {guild.id}")

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        """Reset music state when the bot is disconnected from voice externally."""
        if member.id != self.bot.user.id:
            vc = member.guild.voice_client
            # someone left the bot's channel (mute/deafen updates keep the same channel)
            if vc is not None and before.channel == vc.channel and after.channel != vc.channel and _is_alone(vc):
                self._leave_later(member.guild.id, "alone in channel", ALONE_LEAVE_SECONDS, _is_alone)
            return
        # Bot left a voice channel (kicked, moved out, or disconnected)
        if before.channel is not None and after.channel is None:
            guild = before.channel.guild
            # discord.py leaves and rejoins voice on routine reconnects (~1-2s); only reset if it did not come back
            await asyncio.sleep(5)
            if guild.voice_client is not None and guild.voice_client.is_connected():
                return
            guild_id = guild.id
            if guild_id in self.guild_states:
                state = self.guild_states[guild_id]
                state.end_session()
                state.vc = None
                await self._retire_card(state)
                logger.info(f"Bot was disconnected from voice in guild {guild_id}, state reset.")

    async def send_embed(self, ctx_or_interaction, description, title=None, color=discord.Color.purple(), thumbnail=None):
        logger.debug(f"send_embed: Sending Embed -> Title: {title}, Description: {description[:60]}...")
        embed = discord.Embed(description=description, color=color)
        if title:
            embed.title = title
        if thumbnail:
            embed.set_thumbnail(url=thumbnail)

        if isinstance(ctx_or_interaction, commands.Context):
            await ctx_or_interaction.send(embed=embed)
        else:
            # Handle interaction - check if already responded or deferred
            try:
                if ctx_or_interaction.response.is_done():
                    await ctx_or_interaction.followup.send(embed=embed)
                else:
                    await ctx_or_interaction.response.send_message(embed=embed)
            except discord.errors.InteractionResponded:
                await ctx_or_interaction.followup.send(embed=embed)

    async def _retire_card(self, state):
        """Disable the buttons of the card on screen (its song ended, or a newer card replaces it)."""
        if state.progress_task is not None:
            state.progress_task.cancel()
            state.progress_task = None
        card, state.card = state.card, None
        if card is None:
            return
        card.stop()
        for item in card.walk_children():
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        async with card.edit_lock:  # after any in-flight refresh, so the disabled version lands last
            try:
                await card.message.edit(view=card, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException as e:
                logger.warning(f"_retire_card: could not update the old card -> {e}")

    async def _show_card(self, guild_id: int, ctx_or_interaction=None):
        """Post a card for the current song, as the command reply or else in the /play channel, retiring the old one."""
        state = self.get_guild_state(guild_id)
        await self._retire_card(state)
        if state.current_song is None or (ctx_or_interaction is None and state.text_channel is None):
            return
        card = NowPlayingCard(self, guild_id)
        # the card shows "Added by @user": render the mention without pinging
        kwargs = {'view': card, 'files': card.files, 'allowed_mentions': discord.AllowedMentions.none()}
        try:
            if ctx_or_interaction is None:
                msg = await state.text_channel.send(**kwargs)
            elif isinstance(ctx_or_interaction, commands.Context):
                msg = await ctx_or_interaction.send(**kwargs)
            elif ctx_or_interaction.response.is_done():
                msg = await ctx_or_interaction.followup.send(**kwargs)
            else:
                await ctx_or_interaction.response.send_message(**kwargs)
                msg = await ctx_or_interaction.original_response()
        except discord.HTTPException as e:
            logger.warning(f"_show_card: could not send the card -> {e}")
            return
        # edit later with the bot token: an interaction's own token expires after 15 minutes
        card.message = discord.PartialMessage(channel=msg.channel, id=msg.id)
        state.card = card
        state.progress_task = asyncio.create_task(self._progress_loop(guild_id))

    async def _progress_loop(self, guild_id: int):
        """Move the card's progress bar along while the song plays (cancelled when the card retires)."""
        state = self.get_guild_state(guild_id)
        while True:
            await asyncio.sleep(PROGRESS_UPDATE_SECONDS)
            if state.is_playing and not state.is_paused:
                await self._refresh_card(guild_id)

    async def _refresh_card(self, guild_id: int):
        """Update the card on screen in place (pause state, volume, progress)."""
        state = self.get_guild_state(guild_id)
        card = state.card
        if card is None or state.current_song is None:
            return
        async with card.edit_lock:
            if state.card is not card:  # retired while waiting for the lock
                return
            card.update()
            try:
                # attachments replaces the previous progress image instead of piling up files
                await card.message.edit(view=card, attachments=card.files, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException as e:
                logger.warning(f"_refresh_card: could not update the card -> {e}")

    @staticmethod
    def _set_paused(state, paused: bool):
        (state.vc.pause if paused else state.vc.resume)()
        state.is_paused, state.is_playing = paused, not paused

    async def _stop_playback(self, guild_id: int):
        """Clear the queue, retire the card and leave voice."""
        state = self.get_guild_state(guild_id)
        # clear before disconnecting so the after-callback's play_next finds nothing left to play
        state.end_session()
        vc, state.vc = state.vc, None
        await self._retire_card(state)
        if vc is not None:
            await vc.disconnect()

    def _yt_search(self, query, limit):
        """Search YouTube via yt-dlp, returning a list of flat entry dicts.

        Handles both search terms and direct video URLs. Uses flat extraction
        so it stays fast enough for slash-command autocomplete.
        """
        opts = {
            'quiet': True,
            'no_warnings': True,
            'extract_flat': 'in_playlist',
            'skip_download': True,
            'default_search': f'ytsearch{limit}',
        }
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(query, download=False)
        if not info:
            return []
        entries = info.get('entries')
        if entries is not None:
            return [entry for entry in entries if entry]
        return [info]  # direct URL resolves to a single video

    @staticmethod
    def _entry_to_song(entry):
        """Normalize a yt-dlp entry into the song dict used by the queue."""
        # flat search entries carry the watch URL in 'url'; full extractions in 'webpage_url' ('url' is the stream there).
        # Building youtube.com/watch?v=<id> broke every non-YouTube source (SoundCloud ids are not video ids).
        link = entry.get('webpage_url') or entry.get('url')
        thumbnails = entry.get('thumbnails') or []
        thumbnail = thumbnails[-1].get('url') if thumbnails else entry.get('thumbnail')
        return {
            'source': link,
            'title': entry.get('title', 'Unknown'),
            'duration': format_duration(entry.get('duration')),
            'duration_seconds': entry.get('duration'),  # None for live streams: no progress bar
            'thumbnail': thumbnail,
        }

    def search_yt(self, item):
        logger.debug(f"search_yt: Searching YouTube for '{item}'")
        try:
            entries = self._yt_search(item, limit=1)
            if not entries:
                logger.warning("search_yt: No results found")
                return None
            song = self._entry_to_song(entries[0])
            logger.debug(f"search_yt: Found video -> Title: {song['title']}, Link: {song['source']}")
            return song
        except Exception as e:
            logger.error(f"search_yt: Failed to find or parse results. Error: {e}")
            return None

    def _leave_later(self, guild_id: int, reason: str, delay: int, should_leave):
        """Disconnect after delay seconds if should_leave(vc) still holds. Restarting a reason cancels its old timer."""
        async def timer():
            await asyncio.sleep(delay)
            guild = self.bot.get_guild(guild_id)
            vc = guild.voice_client if guild else None
            if vc is not None and vc.is_connected() and should_leave(vc):
                logger.info(f"Leaving voice in guild {guild_id}: {reason}")
                await vc.disconnect()  # on_voice_state_update then resets the guild state

        timers = self.get_guild_state(guild_id).leave_timers
        if reason in timers:
            timers[reason].cancel()
        timers[reason] = asyncio.create_task(timer())

    async def play_next(self, guild_id: int, frames_played: int = 0):
        # runs after every song ends, so the idle timer always counts from the last song
        self._leave_later(guild_id, "idle", IDLE_LEAVE_SECONDS, _is_idle)
        logger.debug("play_next: Checking queue to play next song...")
        state = self.get_guild_state(guild_id)
        await self._retire_card(state)  # the previous song is over
        state.finish_song(frames_played)

        if len(state.music_queue) > 0:
            state.is_playing = True
            state.is_paused = False  # a new song always starts unpaused
            state.current_song = state.music_queue.pop(0)
            m_url = state.current_song[0]['source']
            logger.debug(f"play_next: Next song URL -> {m_url}")

            if state.vc is None or not state.vc.is_connected():
                logger.warning("play_next: Voice client disconnected, cannot play next song.")
                state.is_playing = False
                state.current_song = None
                return

            # a song yt-dlp cannot fetch ends at once and its after-callback moves on to the next one
            source = discord.PCMVolumeTransformer(YTDLPAudio(m_url), volume=state.volume)
            logger.debug("play_next: Attempting to play the next song.")

            def _after_play(error):
                if error:
                    logger.error(f"play_next: Playback error -> {error}")
                asyncio.run_coroutine_threadsafe(self.play_next(guild_id, source.original.frames_read), self.bot.loop)

            state.vc.play(source, after=_after_play)
            await self._show_card(guild_id)
        else:
            logger.debug("play_next: Queue is empty, stopping playback.")
            state.is_playing = False
            state.current_song = None

    async def play_music(self, ctx_or_interaction, guild_id: int):
        # covers connecting and then failing to start a song, where play_next never runs
        self._leave_later(guild_id, "idle", IDLE_LEAVE_SECONDS, _is_idle)
        logger.debug("play_music: Checking if queue has songs...")
        state = self.get_guild_state(guild_id)
        
        if len(state.music_queue) > 0:
            state.is_playing = True
            state.is_paused = False  # a new song always starts unpaused
            state.current_song = state.music_queue.pop(0)
            m_url = state.current_song[0]['source']
            voice_channel = state.current_song[1]
            song_title = state.current_song[0]['title']
            song_duration = state.current_song[0]['duration']

            logger.debug(f"play_music: Song title -> {song_title}, URL -> {m_url}")

            try:
                # guild.voice_client is the source of truth: state.vc is reset on external disconnects
                # while discord.py may still hold the old client, making connect() raise "Already connected"
                existing = voice_channel.guild.voice_client
                if existing is not None and existing.is_connected():
                    logger.debug("play_music: Moving bot to the new voice channel.")
                    state.vc = existing
                    await state.vc.move_to(voice_channel)
                else:
                    if existing is not None:
                        await existing.disconnect(force=True)
                    logger.debug("play_music: Connecting to voice channel.")
                    state.vc = await voice_channel.connect()
            except Exception as e:
                logger.error(f"play_music: Could not connect to or move to voice channel -> {e}")
                state.is_playing = False
                state.current_song = None
                await self.send_embed(ctx_or_interaction, f"Could not connect to the voice channel: {str(e)}", title="Error", color=discord.Color.red())
                return

            source = discord.PCMVolumeTransformer(YTDLPAudio(m_url), volume=state.volume)

            logger.debug("play_music: Attempting to play the current song.")

            def _after_play(error):
                if error:
                    logger.error(f"play_music: Playback error -> {error}")
                asyncio.run_coroutine_threadsafe(self.play_next(guild_id, source.original.frames_read), self.bot.loop)

            state.vc.play(source, after=_after_play)
        else:
            logger.debug("play_music: Queue is empty, no song to play.")
            state.is_playing = False
            state.current_song = None

    async def play_autocomplete(self, interaction: discord.Interaction, current: str):
        logger.debug(f"play_autocomplete: Autocomplete triggered with input '{current}'")
        # URLs are submitted as typed; resolving them here is slow and playlists exceed 25 choices
        if not current or current.startswith(('http://', 'https://')):
            return []
        try:
            loop = asyncio.get_running_loop()
            # Discord drops autocomplete answers after 3s (404 Unknown interaction)
            entries = await asyncio.wait_for(loop.run_in_executor(None, self._yt_search, current, 5), timeout=2.5)
            choices = []
            for entry in entries:
                song = self._entry_to_song(entry)
                choices.append(
                    app_commands.Choice(
                        name=f"{song['title'][:80]} - {song['duration']}",
                        value=song['source'],
                    )
                )
            return choices
        except TimeoutError:
            return []
        except Exception as e:
            logger.error(f"play_autocomplete: Error during autocomplete: {e}")
            return []

    @commands.command(name="play", help="Plays a selected song from YouTube")
    async def play(self, ctx, *, query: str):
        logger.info(f"command:play: Called with query -> {query}")
        await self._play(ctx, query)

    @app_commands.command(name="play", description="Plays a selected song from YouTube")
    @app_commands.autocomplete(query=play_autocomplete)
    async def slash_play(self, interaction: discord.Interaction, query: str):
        logger.info(f"slash command:play: Called with query -> {query}")
        await self._play(interaction, query)

    async def _play(self, ctx_or_interaction, query):
        logger.debug(f"_play: Attempting to play -> {query}")
        if isinstance(ctx_or_interaction, commands.Context):
            if ctx_or_interaction.guild is None:
                await ctx_or_interaction.send("Music commands can only be used in a server.")
                return
            author = ctx_or_interaction.author
            guild_id = ctx_or_interaction.guild.id
        else:
            if ctx_or_interaction.guild_id is None:
                await ctx_or_interaction.response.send_message("Music commands can only be used in a server.")
                return
            author = ctx_or_interaction.user
            guild_id = ctx_or_interaction.guild_id
            # Defer slash command response to avoid 3-second interaction timeout
            if not ctx_or_interaction.response.is_done():
                await ctx_or_interaction.response.defer()

        state = self.get_guild_state(guild_id)

        try:
            voice_channel = author.voice.channel
            logger.debug(f"_play: Found voice channel -> {voice_channel}")
        except AttributeError:
            logger.warning("_play: User not in a voice channel.")
            await self.send_embed(ctx_or_interaction, "You need to connect to a voice channel first!", title="Error", color=discord.Color.red())
            return

        loop = asyncio.get_running_loop()
        song = await loop.run_in_executor(None, self.search_yt, query)
        if song is None:
            logger.warning("_play: search_yt returned None.")
            await self.send_embed(ctx_or_interaction, "Could not download the song. Incorrect format or unsupported type. Please try another keyword.", title="Error", color=discord.Color.red())
            return

        song['requester_id'] = author.id
        state.text_channel = ctx_or_interaction.channel
        state.music_queue.append([song, voice_channel])
        logger.info(f"_play: Added song '{song['title']}' to queue. Queue length is now {len(state.music_queue)}")

        if state.is_paused:
            logger.debug("_play: Bot is paused, resuming and queuing new song.")
            self._set_paused(state, False)
            await self.send_embed(
                ctx_or_interaction,
                f"Resumed playback and added **'{song['title']}'** (Duration: {song['duration']}) to the queue",
                color=discord.Color.green(),
                thumbnail=song['thumbnail'],
            )
            await self._refresh_card(guild_id)
        elif state.is_playing:
            logger.debug("_play: Already playing, just adding to queue.")
            await self.send_embed(
                ctx_or_interaction,
                f"**#{len(state.music_queue)} - '{song['title']}'** (Duration: {song['duration']}) added to the queue",
                color=discord.Color.green(),
                thumbnail=song['thumbnail'],
            )
        else:
            logger.debug("_play: Not playing, will start now.")
            # claim playback before awaiting, or a second /play arriving meanwhile also starts play_music
            state.is_playing = True
            await self.play_music(ctx_or_interaction, guild_id)
            if state.current_song is not None:  # play_music already reported its own failures
                await self._show_card(guild_id, ctx_or_interaction)

    @commands.command(name="pause", help="Pauses the current song being played")
    async def pause(self, ctx):
        logger.info("command:pause called.")
        await self._pause(ctx)

    @app_commands.command(name="pause", description="Pauses the current song being played")
    async def slash_pause(self, interaction: discord.Interaction):
        logger.info("slash command:pause called.")
        await self._pause(interaction)

    async def _pause(self, ctx_or_interaction):
        logger.debug("_pause: Attempting to pause.")
        if isinstance(ctx_or_interaction, commands.Context):
            if ctx_or_interaction.guild is None:
                await ctx_or_interaction.send("Music commands can only be used in a server.")
                return
            guild_id = ctx_or_interaction.guild.id
        else:
            if ctx_or_interaction.guild_id is None:
                await ctx_or_interaction.response.send_message("Music commands can only be used in a server.")
                return
            guild_id = ctx_or_interaction.guild_id
        
        state = self.get_guild_state(guild_id)
        
        if state.is_playing and state.vc is not None:
            self._set_paused(state, True)
            await self.send_embed(ctx_or_interaction, "Paused the current song", color=discord.Color.orange())
            await self._refresh_card(guild_id)
        else:
            logger.warning("_pause: No song is currently playing.")
            await self.send_embed(ctx_or_interaction, "No song is currently playing.", color=discord.Color.red())

    @commands.command(name="resume", help="Resumes playing with the Discord bot")
    async def resume(self, ctx):
        logger.info("command:resume called.")
        await self._resume(ctx)

    @app_commands.command(name="resume", description="Resumes playing with the Discord bot")
    async def slash_resume(self, interaction: discord.Interaction):
        logger.info("slash command:resume called.")
        await self._resume(interaction)

    async def _resume(self, ctx_or_interaction):
        logger.debug("_resume: Attempting to resume.")
        if isinstance(ctx_or_interaction, commands.Context):
            if ctx_or_interaction.guild is None:
                await ctx_or_interaction.send("Music commands can only be used in a server.")
                return
            guild_id = ctx_or_interaction.guild.id
        else:
            if ctx_or_interaction.guild_id is None:
                await ctx_or_interaction.response.send_message("Music commands can only be used in a server.")
                return
            guild_id = ctx_or_interaction.guild_id
        
        state = self.get_guild_state(guild_id)
        
        if state.is_paused and state.vc is not None:
            self._set_paused(state, False)
            await self.send_embed(ctx_or_interaction, "Resumed the current song", color=discord.Color.green())
            await self._refresh_card(guild_id)
        else:
            logger.warning("_resume: Bot is not paused, cannot resume.")
            await self.send_embed(ctx_or_interaction, "No song is paused.", color=discord.Color.red())

    @commands.command(name="skip", help="Skips the current song being played")
    async def skip(self, ctx):
        logger.info("command:skip called.")
        await self._skip(ctx)

    @app_commands.command(name="skip", description="Skips the current song being played")
    async def slash_skip(self, interaction: discord.Interaction):
        logger.info("slash command:skip called.")
        await self._skip(interaction)

    async def _skip(self, ctx_or_interaction):
        logger.debug("_skip: Attempting to skip current song.")
        if isinstance(ctx_or_interaction, commands.Context):
            if ctx_or_interaction.guild is None:
                await ctx_or_interaction.send("Music commands can only be used in a server.")
                return
            guild_id = ctx_or_interaction.guild.id
        else:
            if ctx_or_interaction.guild_id is None:
                await ctx_or_interaction.response.send_message("Music commands can only be used in a server.")
                return
            guild_id = ctx_or_interaction.guild_id
        
        state = self.get_guild_state(guild_id)
        
        if state.vc is not None and (state.vc.is_playing() or state.is_paused):
            state.transition = 'skip'  # a skip moves on even when looping the song
            state.vc.stop()
            state.is_paused = False  # the next song starts unpaused
            # play_next is triggered automatically by the after callback
            await self.send_embed(ctx_or_interaction, "Skipped the current song", color=discord.Color.green())
        else:
            logger.warning("_skip: There is no current song playing to skip.")
            await self.send_embed(ctx_or_interaction, "No song is currently playing.", color=discord.Color.red())

    # Lyrics
    @commands.command(name="lyrics", help="Prints the lyrics of the current song being played")
    async def lyrics(self, ctx):
        logger.info("command:lyrics called.")
        await self._lyrics(ctx)

    @app_commands.command(name="lyrics", description="Prints the lyrics of the current song being played")
    async def slash_lyrics(self, interaction: discord.Interaction):
        logger.info("slash command:lyrics called.")
        await self._lyrics(interaction)

    async def _lyrics(self, ctx_or_interaction):
        logger.debug("_lyrics: Attempting to fetch lyrics.")
        if isinstance(ctx_or_interaction, commands.Context):
            if ctx_or_interaction.guild is None:
                await ctx_or_interaction.send("Music commands can only be used in a server.")
                return
            guild_id = ctx_or_interaction.guild.id
        else:
            if ctx_or_interaction.guild_id is None:
                await ctx_or_interaction.response.send_message("Music commands can only be used in a server.")
                return
            guild_id = ctx_or_interaction.guild_id
            # Defer slash command response to avoid 3-second interaction timeout
            if not ctx_or_interaction.response.is_done():
                await ctx_or_interaction.response.defer()
        
        state = self.get_guild_state(guild_id)
        
        if state.vc is None or (not state.vc.is_playing() and not state.is_paused):
            logger.warning("_lyrics: No song is currently playing or paused.")
            await self.send_embed(ctx_or_interaction, "No song is currently playing.", title="Error", color=discord.Color.red())
            return

        # Check if current_song exists
        if state.current_song is None:
            logger.warning("_lyrics: current_song is None.")
            await self.send_embed(ctx_or_interaction, "No song information available.", title="Error", color=discord.Color.red())
            return

        logger.debug(f"_lyrics: Current song title -> {state.current_song[0]['title']}")
        artist, song_title = extract_artist_and_song(state.current_song[0]['title'])
        logger.debug(f"_lyrics: Extracted -> Artist: {artist}, Title: {song_title}")

        if not artist or not song_title:
            logger.warning("_lyrics: Could not extract artist/song from the title, skipping lyrics fetch.")
            await self.send_embed(ctx_or_interaction, "Could not determine artist and song title for lyrics.", title="Error", color=discord.Color.red())
            return

        lyrics_url = f"https://api.lyrics.ovh/v1/{quote(artist, safe='')}/{quote(song_title, safe='')}"
        logger.debug(f"_lyrics: Lyrics URL -> {lyrics_url}")

        # Use async HTTP request instead of blocking requests
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                async with session.get(lyrics_url) as response:
                    if response.status == 200:
                        data = await response.json()
                        lyrics = data.get('lyrics', None)
                        if lyrics:
                            # embed limit is 4096 including the header and title added below
                            if len(lyrics) > 3700:
                                lyrics = lyrics[:3700] + "\n\n...(lyrics truncated)"
                            logger.info("_lyrics: Lyrics found, sending embed.")
                            await self.send_embed(ctx_or_interaction, f"**Lyrics for '{song_title}':**\n\n{lyrics}", color=discord.Color.green())
                        else:
                            logger.warning("_lyrics: Lyrics not found in API response.")
                            await self.send_embed(ctx_or_interaction, "Lyrics not found.", title="Error", color=discord.Color.red())
                    else:
                        logger.warning("_lyrics: Failed to fetch lyrics from API.")
                        await self.send_embed(ctx_or_interaction, "Could not fetch lyrics.", title="Error", color=discord.Color.red())
        except (aiohttp.ClientError, TimeoutError) as e:
            logger.error(f"_lyrics: HTTP error fetching lyrics: {e!r}")
            await self.send_embed(ctx_or_interaction, "Could not fetch lyrics.", title="Error", color=discord.Color.red())

    # Queue
    @commands.command(name="queue", help="Displays the current song queue")
    async def queue(self, ctx):
        logger.info("command:queue called.")
        await self._queue(ctx)

    @app_commands.command(name="queue", description="Displays the current song queue")
    async def slash_queue(self, interaction: discord.Interaction):
        logger.info("slash command:queue called.")
        await self._queue(interaction)

    async def _queue(self, ctx_or_interaction):
        logger.debug("_queue: Attempting to display queue.")
        if isinstance(ctx_or_interaction, commands.Context):
            if ctx_or_interaction.guild is None:
                await ctx_or_interaction.send("Music commands can only be used in a server.")
                return
            guild_id = ctx_or_interaction.guild.id
        else:
            if ctx_or_interaction.guild_id is None:
                await ctx_or_interaction.response.send_message("Music commands can only be used in a server.")
                return
            guild_id = ctx_or_interaction.guild_id
        
        state = self.get_guild_state(guild_id)
        
        retval = ""
        for i in range(len(state.music_queue)):
            song_title = state.music_queue[i][0]['title']
            song_duration = state.music_queue[i][0]['duration']
            retval += f"#{i + 1} - {song_title} ({song_duration})\n"

        if len(retval) > 3900:  # embed description limit is 4096
            retval = retval[:3900].rsplit("\n", 1)[0] + f"\n...and more ({len(state.music_queue)} songs total)\n"
        if retval:
            logger.debug("_queue: Queue contents found.")
            await self.send_embed(ctx_or_interaction, f"**Queue:**\n{retval}", color=discord.Color.orange())
        else:
            logger.debug("_queue: Queue is empty.")
            await self.send_embed(ctx_or_interaction, "No music in queue", title="Queue", color=discord.Color.red())

    @commands.command(name="stop", help="Stops playing music and clears the queue")
    async def stop(self, ctx):
        logger.info("command:stop called.")
        await self._stop(ctx)

    @app_commands.command(name="stop", description="Stops playing music and clears the queue")
    async def slash_stop(self, interaction: discord.Interaction):
        logger.info("slash command:stop called.")
        await self._stop(interaction)

    async def _stop(self, ctx_or_interaction):
        logger.debug("_stop: Attempting to stop and clear queue.")
        if isinstance(ctx_or_interaction, commands.Context):
            if ctx_or_interaction.guild is None:
                await ctx_or_interaction.send("Music commands can only be used in a server.")
                return
            guild_id = ctx_or_interaction.guild.id
        else:
            if ctx_or_interaction.guild_id is None:
                await ctx_or_interaction.response.send_message("Music commands can only be used in a server.")
                return
            guild_id = ctx_or_interaction.guild_id
        
        await self._stop_playback(guild_id)
        await self.send_embed(ctx_or_interaction, "Stopped playing music and cleared the queue.", color=discord.Color.red())

    # Now Playing
    @app_commands.command(name="nowplaying", description="Shows the currently playing song")
    async def slash_nowplaying(self, interaction: discord.Interaction):
        logger.info("slash command:nowplaying called.")
        await self._nowplaying(interaction)

    @commands.command(name="nowplaying", aliases=["np"], help="Shows the currently playing song")
    async def nowplaying(self, ctx):
        logger.info("command:nowplaying called.")
        await self._nowplaying(ctx)

    async def _nowplaying(self, ctx_or_interaction):
        logger.debug("_nowplaying: Attempting to show current song.")
        if isinstance(ctx_or_interaction, commands.Context):
            if ctx_or_interaction.guild is None:
                await ctx_or_interaction.send("Music commands can only be used in a server.")
                return
            guild_id = ctx_or_interaction.guild.id
        else:
            if ctx_or_interaction.guild_id is None:
                await ctx_or_interaction.response.send_message("Music commands can only be used in a server.")
                return
            guild_id = ctx_or_interaction.guild_id

        state = self.get_guild_state(guild_id)

        if state.current_song is not None and (state.is_playing or state.is_paused):
            await self._show_card(guild_id, ctx_or_interaction)
        else:
            await self.send_embed(ctx_or_interaction, "No song is currently playing.", color=discord.Color.red())

    # Remove from queue
    @app_commands.command(name="removequeue", description="Remove a song from the queue by position")
    @app_commands.describe(position="Position in queue (1, 2, 3...)")
    async def slash_removequeue(self, interaction: discord.Interaction, position: int):
        logger.info(f"slash command:removequeue called with position {position}.")
        await self._removequeue(interaction, position)

    @commands.command(name="removequeue", aliases=["rq"], help="Remove a song from the queue by position")
    async def removequeue(self, ctx, position: int):
        logger.info(f"command:removequeue called with position {position}.")
        await self._removequeue(ctx, position)

    async def _removequeue(self, ctx_or_interaction, position: int):
        logger.debug(f"_removequeue: Removing position {position} from queue.")
        if isinstance(ctx_or_interaction, commands.Context):
            if ctx_or_interaction.guild is None:
                await ctx_or_interaction.send("Music commands can only be used in a server.")
                return
            guild_id = ctx_or_interaction.guild.id
        else:
            if ctx_or_interaction.guild_id is None:
                await ctx_or_interaction.response.send_message("Music commands can only be used in a server.")
                return
            guild_id = ctx_or_interaction.guild_id

        state = self.get_guild_state(guild_id)
        index = position - 1

        if index < 0 or index >= len(state.music_queue):
            await self.send_embed(
                ctx_or_interaction,
                f"Invalid position. Queue has {len(state.music_queue)} song(s).",
                title="Error",
                color=discord.Color.red()
            )
            return

        removed = state.music_queue.pop(index)
        removed_title = removed[0]['title']
        await self.send_embed(
            ctx_or_interaction,
            f"Removed **{removed_title}** from position #{position} in the queue.",
            color=discord.Color.green()
        )


MIN_VOLUME, MAX_VOLUME, VOLUME_STEP = 0.1, 2.0, 0.1


class NowPlayingCard(discord.ui.LayoutView):
    """Now-playing card (Components V2) for one song.

    One instance lives for the whole song: update() changes it in place, so its buttons keep their
    ids and stay registered. Replacing the view on every refresh made clicks that landed between
    the old view stopping and the new one registering fail with "didn't respond".
    """

    def __init__(self, cog: MusicCog, guild_id: int):
        super().__init__(timeout=None)  # lives as long as its song; the cog retires it
        self.cog = cog
        self.guild_id = guild_id
        self.message = None  # PartialMessage, set by the cog once sent
        self.edit_lock = asyncio.Lock()  # keeps edits in order so an older render never lands last
        state = cog.get_guild_state(guild_id)
        song, voice_channel = state.current_song

        info = (
            f"**[{discord.utils.escape_markdown(song['title'])}]({song['source']})**\n"
            f"- Added by <@{song['requester_id']}>\n"
            f"- {voice_channel.mention}"
        )
        thumbnail = song.get('thumbnail')
        self.total = song.get('duration_seconds')
        self.heading = discord.ui.TextDisplay("")
        self.volume_text = discord.ui.TextDisplay("")
        self.progress = discord.ui.MediaGallery()
        self.pause_button = self._button("Pause", discord.ButtonStyle.primary, self.on_pause_click)
        self.vol_down = self._button("Vol -", discord.ButtonStyle.secondary, lambda i: self._change_volume(i, -VOLUME_STEP))
        self.vol_up = self._button("Vol +", discord.ButtonStyle.secondary, lambda i: self._change_volume(i, VOLUME_STEP))
        self.prev_button = self._button("Previous", discord.ButtonStyle.secondary, self.on_previous_click)
        self.loop_button = self._button("Loop", discord.ButtonStyle.secondary, self.on_loop_click)
        self.add_item(discord.ui.Container(
            self.heading,
            discord.ui.Separator(),
            discord.ui.Section(info, accessory=discord.ui.Thumbnail(thumbnail)) if thumbnail else discord.ui.TextDisplay(info),
            self.volume_text,
            *([self.progress] if self.total else []),
            discord.ui.ActionRow(
                self.prev_button,
                self.pause_button,
                self._button("Skip", discord.ButtonStyle.secondary, self.on_skip_click),
                self._button("Stop", discord.ButtonStyle.danger, self.on_stop_click),
            ),
            discord.ui.ActionRow(
                self._button("Shuffle", discord.ButtonStyle.secondary, self.on_shuffle_click),
                self.loop_button,
                self.vol_down,
                self.vol_up,
            ),
            accent_colour=discord.Color.purple(),
        ))
        self.update()

    def update(self):
        """Bring the card in line with the guild state; self.files must go out with the next send/edit."""
        state = self.cog.get_guild_state(self.guild_id)
        self.heading.content = "### Paused" if state.is_paused else "### Now playing"
        self.volume_text.content = f"Volume: `{round(state.volume * 100)}%`"
        self.pause_button.label = "Resume" if state.is_paused else "Pause"
        self.vol_down.disabled = state.volume <= MIN_VOLUME
        self.vol_up.disabled = state.volume >= MAX_VOLUME
        self.prev_button.disabled = not state.history
        self.loop_button.label = f"Loop: {state.loop.capitalize()}"
        self.loop_button.style = discord.ButtonStyle.success if state.loop != 'off' else discord.ButtonStyle.secondary
        self.files = []
        if self.total:
            self.files = [render_progress(elapsed_seconds(state), self.total)]
            self.progress.items = [discord.MediaGalleryItem(self.files[0])]

    @staticmethod
    def _button(label, style, callback, disabled=False):
        button = discord.ui.Button(label=label, style=style, disabled=disabled)
        button.callback = callback
        return button

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # a card whose retire-edit failed may still show live buttons: never let it drive the current song
        if self.cog.get_guild_state(self.guild_id).card is self:
            return True
        await interaction.response.send_message("This player is outdated, use /nowplaying for the current one.", ephemeral=True)
        return False

    async def on_pause_click(self, interaction: discord.Interaction):
        state = self.cog.get_guild_state(self.guild_id)
        if state.vc is not None:
            self.cog._set_paused(state, not state.is_paused)
        await interaction.response.defer()
        await self.cog._refresh_card(self.guild_id)

    async def on_previous_click(self, interaction: discord.Interaction):
        state = self.cog.get_guild_state(self.guild_id)
        await interaction.response.defer()
        if state.vc is not None and (state.vc.is_playing() or state.is_paused) and state.go_back():
            state.is_paused = False
            state.vc.stop()  # play_next starts the previous song and posts its card

    async def on_shuffle_click(self, interaction: discord.Interaction):
        state = self.cog.get_guild_state(self.guild_id)
        if len(state.music_queue) < 2:
            await interaction.response.send_message("Add at least 2 songs to the queue to shuffle it.", ephemeral=True)
            return
        random.shuffle(state.music_queue)
        await interaction.response.send_message(f"Shuffled the {len(state.music_queue)} songs in the queue.", ephemeral=True)

    async def on_loop_click(self, interaction: discord.Interaction):
        state = self.cog.get_guild_state(self.guild_id)
        state.loop = LOOP_MODES[(LOOP_MODES.index(state.loop) + 1) % len(LOOP_MODES)]
        await interaction.response.defer()
        await self.cog._refresh_card(self.guild_id)

    async def on_skip_click(self, interaction: discord.Interaction):
        state = self.cog.get_guild_state(self.guild_id)
        await interaction.response.defer()
        if state.vc is not None and (state.vc.is_playing() or state.is_paused):
            state.transition = 'skip'  # a skip moves on even when looping the song
            state.is_paused = False
            state.vc.stop()  # play_next retires this card and posts the next song's

    async def on_stop_click(self, interaction: discord.Interaction):
        await interaction.response.defer()
        await self.cog._stop_playback(self.guild_id)

    async def _change_volume(self, interaction: discord.Interaction, delta: float):
        state = self.cog.get_guild_state(self.guild_id)
        state.volume = round(min(MAX_VOLUME, max(MIN_VOLUME, state.volume + delta)), 1)
        if state.vc is not None and isinstance(state.vc.source, discord.PCMVolumeTransformer):
            state.vc.source.volume = state.volume
        await interaction.response.defer()
        await self.cog._refresh_card(self.guild_id)


async def setup(bot: commands.Bot):
    logger.info("setup: Adding MusicCog to bot.")
    await bot.add_cog(MusicCog(bot))
