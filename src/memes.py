import os
import random
import logging
import praw
import discord
from discord import app_commands
from discord.ext import commands
from collections import deque

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

# Load environment variables from .env file
load_dotenv()

REDDIT_CLIENT_ID = os.getenv('REDDIT_CLIENT_ID')
REDDIT_CLIENT_SECRET = os.getenv('REDDIT_CLIENT_SECRET')
USER_AGENT = os.getenv('USER_AGENT')

# Validate Reddit API credentials
if not REDDIT_CLIENT_ID or not REDDIT_CLIENT_SECRET:
    logger.warning("Reddit API credentials not configured. /meme command will not work.")
    reddit = None
else:
    if not USER_AGENT:
        logger.warning("USER_AGENT not configured. Using default user agent.")
    REDDIT_USER_AGENT = f'MyDiscordBot/1.0 (by /u/{USER_AGENT or "unknown"})'

    # Initialize Reddit with proper configuration for NSFW access
    reddit = praw.Reddit(
        client_id=REDDIT_CLIENT_ID,
        client_secret=REDDIT_CLIENT_SECRET,
        user_agent=REDDIT_USER_AGENT,
        check_for_async=False
    )

    # Enable NSFW content access - read_only mode still allows accessing public NSFW content
    reddit.read_only = True

sent_posts = deque(maxlen=1000)  # Use deque with max length for automatic cleanup

def fetch_top_posts(subreddit_name):
    if reddit is None:
        logger.warning("Reddit API not configured")
        return []
    # errors propagate so the /meme handler can tell not-found, private and auth failures apart
    top_posts = reddit.subreddit(subreddit_name).top(time_filter='month', limit=100)
    return [post for post in top_posts if not post.stickied]

def get_unique_random_post_info(posts, allow_nsfw=True):
    unsent_posts = [
        post for post in posts
        if post.id not in sent_posts and (allow_nsfw or not post.over_18)
    ]
    if not unsent_posts:
        return None
    random_post = random.choice(unsent_posts)
    
    # Determine image URL - handle various Reddit image formats
    image_url = None
    try:
        # Direct image links
        if random_post.url.endswith(('jpg', 'jpeg', 'png', 'gif')):
            image_url = random_post.url
        # i.redd.it images
        elif 'i.redd.it' in random_post.url:
            image_url = random_post.url
        # Preview images (for NSFW and other content)
        elif hasattr(random_post, 'preview'):
            if 'images' in random_post.preview and len(random_post.preview['images']) > 0:
                # Get the highest quality preview image
                source = random_post.preview['images'][0]['source']
                image_url = source['url'].replace('&amp;', '&')
        # v.redd.it or other Reddit-hosted content
        elif hasattr(random_post, 'media') and random_post.media:
            if 'reddit_video' in random_post.media:
                # For videos, use the thumbnail
                if hasattr(random_post, 'thumbnail') and random_post.thumbnail.startswith('http'):
                    image_url = random_post.thumbnail
    except Exception as e:
        logger.error(f"Error extracting image URL: {e}")
    
    post_info = {
        "id": random_post.id,
        "title": random_post.title,
        "score": random_post.score,
        "url": random_post.url,
        "subreddit": random_post.subreddit.display_name,
        "author": str(random_post.author) if random_post.author else "[deleted]",
        "created_utc": random_post.created_utc,
        "image_url": image_url,
        "nsfw": random_post.over_18
    }
    return post_info

# Popular subreddits for autocomplete suggestions
POPULAR_SUBREDDITS = [
    "ProgrammerHumor", "funny", "memes", "dankmemes", "wholesomememes",
    "aww", "pics", "gaming", "technews", "todayilearned",
    "Showerthoughts", "science", "technology", "EarthPorn", "space",
    "movies", "music", "books", "AskReddit", "explainlikeimfive"
]

def register_memes(bot: commands.Bot):
    async def subreddit_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        """Autocomplete function to suggest popular subreddits"""
        current_lower = current.lower().replace('r/', '')
        # Filter subreddits that match the current input
        matches = [sub for sub in POPULAR_SUBREDDITS if current_lower in sub.lower()]
        # Return up to 25 matches (Discord limit)
        return [app_commands.Choice(name=f"r/{sub}", value=sub) for sub in matches[:25]]
    
    @bot.tree.command(name="meme", description="Get a random post from any subreddit (default: r/ProgrammerHumor)")
    @app_commands.describe(subreddit="Type any subreddit name (e.g., 'funny', 'memes', 'aww')")
    @app_commands.autocomplete(subreddit=subreddit_autocomplete)
    async def meme(interaction: discord.Interaction, subreddit: str = POPULAR_SUBREDDITS[0]):
        # Clean the subreddit name (remove r/ prefix if present)
        subreddit = subreddit.strip().removeprefix('/').removeprefix('r/')
        
        try:
            # Defer the response to prevent timeout for slow requests
            await interaction.response.defer()
            
            posts = await bot.loop.run_in_executor(None, fetch_top_posts, subreddit)
            
            if not posts:
                await interaction.followup.send(f"Could not find any posts in r/{subreddit}. Please check the subreddit name and try again.")
                return
                
            # unknown channel types (DMs, uncached channels) count as SFW
            allow_nsfw = getattr(interaction.channel, "is_nsfw", lambda: False)()
            post_info = get_unique_random_post_info(posts, allow_nsfw=allow_nsfw)

            if post_info is None:
                if not allow_nsfw:
                    await interaction.followup.send("No new safe-for-work posts available right now. NSFW posts can only be shown in age-restricted channels.")
                else:
                    await interaction.followup.send("No new posts available at the moment. Please try again later.")
                return

            # Track post immediately to prevent duplicates from concurrent requests
            sent_posts.append(post_info['id'])

            # Set embed color based on NSFW status
            embed_color = discord.Color.red() if post_info.get('nsfw', False) else discord.Color.blue()
            # Reddit titles go up to 300 chars, embed titles to 256
            embed = discord.Embed(title=post_info['title'][:256], url=post_info['url'], color=embed_color)
            
            # Add NSFW warning if applicable
            if post_info.get('nsfw', False):
                embed.add_field(name="⚠️ NSFW", value="This post is marked as NSFW", inline=False)
            
            embed.add_field(name="Score", value=f"⬆️ {post_info['score']}", inline=True)
            embed.add_field(name="Subreddit", value=f"r/{post_info['subreddit']}", inline=True)
            embed.add_field(name="Author", value=f"u/{post_info['author']}", inline=True)

            if post_info['image_url']:
                embed.set_image(url=post_info['image_url'])

            # Mark the message as NSFW if the post is NSFW
            await interaction.followup.send(embed=embed)

        except Exception as e:
            error_message = str(e).lower()
            if 'redirect' in error_message or 'not found' in error_message or '404' in error_message:
                await interaction.followup.send(f"❌ Subreddit r/{subreddit} not found. Please check the spelling and try again.", ephemeral=True)
            elif 'private' in error_message or 'forbidden' in error_message or '403' in error_message:
                await interaction.followup.send(f"❌ r/{subreddit} is private or restricted. Try a different subreddit.", ephemeral=True)
            else:
                logger.error(f"Error fetching from r/{subreddit}: {e}")
                await interaction.followup.send(f"❌ An error occurred while fetching from r/{subreddit}. Please try again.", ephemeral=True)
