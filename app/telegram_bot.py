import asyncio
import logging
import os
import tempfile
import secrets
import hashlib
from typing import Optional, Dict
from pathlib import Path
from datetime import datetime, timedelta

from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes
from telegram.constants import ParseMode

import yt_dlp

from app.config.database import init_db
from app.download_requests.enums.download_status import DownloadStatus
from app.download_requests.models.download_request_entity import DownloadRequestEntity
from app.download_requests.repositories.download_request_repository import DownloadRequestRepository
from app.download_requests.schemas.download_request_create_schema import DownloadRequestCreateSchema
from app.services.s3_client import get_s3_client

# Configure logging
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# Hardcoded credentials (for Heroku)
MONGODB_URI = "mongodb+srv://sandeep:fpA5BAT3VqCq0THj@cluster0.bege5a8.mongodb.net/destinymusic?retryWrites=true&w=majority&appName=Cluster0"
TELEGRAM_BOT_TOKEN = "7420812489:AAFW7mmiXa6kzo_ZGMlHiDBRITgB-61_ENk"

# Store API keys in memory (in production, use database)
API_KEYS: Dict[str, Dict] = {}

class TelegramBot:
    def __init__(self):
        self.token = TELEGRAM_BOT_TOKEN
        self.application = Application.builder().token(self.token).build()
        self.db = None
        self.s3_client = None
        
        # Add handlers
        self.application.add_handler(CommandHandler("start", self.start_command))
        self.application.add_handler(CommandHandler("help", self.help_command))
        self.application.add_handler(CommandHandler("api", self.api_command))
        self.application.add_handler(CommandHandler("key", self.generate_api_key))
        self.application.add_handler(CommandHandler("download", self.download_command))
        self.application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.handle_message))
        
    async def initialize(self):
        """Initialize database and S3 client"""
        try:
            # Override environment variable for MongoDB
            os.environ["MONGO_URI"] = MONGODB_URI
            os.environ["MONGO_ROOT_USERNAME"] = "sandeep"
            os.environ["MONGO_ROOT_PASSWORD"] = "fpA5BAT3VqCq0THj"
            
            # Initialize database
            self.db = await init_db()
            logger.info("Database initialized successfully")
            
            # Initialize S3 client (will use environment variables or defaults)
            self.s3_client = get_s3_client()
            logger.info("S3 client initialized successfully")
            
        except Exception as e:
            logger.error(f"Failed to initialize: {e}")
            raise
    
    async def start_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /start command"""
        welcome_message = (
            "🎵 **Welcome to YouTube Music Download Bot!**\n\n"
            "**For Users:**\n"
            "• Send me a YouTube link to download music\n\n"
            "**For Developers:**\n"
            "• `/api` - Get API documentation\n"
            "• `/key` - Generate API key for your bot\n"
            "• `/download <url>` - Download specific URL\n\n"
            "**Usage:** Just paste a YouTube URL!"
        )
        await update.message.reply_text(welcome_message, parse_mode=ParseMode.MARKDOWN)
    
    async def help_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /help command"""
        help_message = (
            "🔧 **How to use this bot:**\n\n"
            "**For Users:**\n"
            "1. Send YouTube URL → Bot downloads and sends MP3\n"
            "2. Use `/download <url>` for specific downloads\n\n"
            "**For Developers:**\n"
            "1. `/key` → Generate API key\n"
            "2. Use API endpoints with your key\n"
            "3. Download songs programmatically\n\n"
            "**API Features:**\n"
            "• Download by URL\n"
            "• Get download status\n"
            "• Fetch download history\n"
            "• High-quality MP3 output"
        )
        await update.message.reply_text(help_message, parse_mode=ParseMode.MARKDOWN)
    
    async def api_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /api command - Show API documentation"""
        api_docs = (
            "🔌 **API Documentation**\n\n"
            "**Base URL:** `https://your-heroku-app.herokuapp.com/api/v1`\n\n"
            "**Endpoints:**\n\n"
            "1. **Download Song**\n"
            "```\nPOST /download\nAuthorization: Bearer YOUR_API_KEY\nContent-Type: application/json\n\n{\n  \"url\": \"https://youtube.com/watch?v=...\",\n  \"format\": \"mp3\"\n}\n```\n\n"
            "2. **Get Download Status**\n"
            "```\nGET /status/{request_id}\nAuthorization: Bearer YOUR_API_KEY\n```\n\n"
            "3. **Get Download History**\n"
            "```\nGET /history\nAuthorization: Bearer YOUR_API_KEY\n```\n\n"
            "**Response Format:**\n"
            "```json\n{\n  \"success\": true,\n  \"data\": {\n    \"download_url\": \"https://...\",\n    \"file_name\": \"song.mp3\",\n    \"status\": \"completed\"\n  }\n}\n```\n\n"
            "**Get API Key:** Use `/key` command"
        )
        await update.message.reply_text(api_docs, parse_mode=ParseMode.MARKDOWN)
    
    async def generate_api_key(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /key command - Generate API key for user"""
        user_id = update.message.from_user.id
        username = update.message.from_user.username or f"user_{user_id}"
        
        # Generate unique API key
        api_key = secrets.token_urlsafe(32)
        key_hash = hashlib.sha256(api_key.encode()).hexdigest()
        
        # Store API key info
        API_KEYS[key_hash] = {
            "user_id": user_id,
            "username": username,
            "created_at": datetime.now(),
            "expires_at": datetime.now() + timedelta(days=365),  # 1 year validity
            "usage_count": 0
        }
        
        # Create API key message
        key_message = (
            "🔑 **Your API Key Generated!**\n\n"
            f"**API Key:** `{api_key}`\n"
            f"**Username:** `{username}`\n"
            f"**Valid Until:** `{API_KEYS[key_hash]['expires_at'].strftime('%Y-%m-%d')}`\n\n"
            "**Usage:**\n"
            "```\nAuthorization: Bearer {api_key}\n```\n\n"
            "**API Base URL:**\n"
            "`https://your-heroku-app.herokuapp.com/api/v1`\n\n"
            "**Example Request:**\n"
            "```bash\ncurl -X POST \\\n  https://your-heroku-app.herokuapp.com/api/v1/download \\\n  -H \"Authorization: Bearer {api_key}\" \\\n  -H \"Content-Type: application/json\" \\\n  -d '{{\"url\": \"https://youtube.com/watch?v=...\"}}'\n```\n\n"
            "⚠️ **Keep this key secret!**"
        )
        
        await update.message.reply_text(key_message, parse_mode=ParseMode.MARKDOWN)
        
        # Send private message with key details
        private_message = (
            "🔐 **API Key Details**\n\n"
            f"**Key:** `{api_key}`\n"
            f"**Created:** `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
            f"**Expires:** `{API_KEYS[key_hash]['expires_at'].strftime('%Y-%m-%d %H:%M:%S')}`\n\n"
            "**Store this safely!**"
        )
        
        try:
            await context.bot.send_message(
                chat_id=user_id,
                text=private_message,
                parse_mode=ParseMode.MARKDOWN
            )
        except Exception as e:
            logger.error(f"Could not send private message: {e}")
    
    async def download_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle /download <url> command"""
        if not context.args:
            await update.message.reply_text(
                "❌ Please provide a YouTube URL.\n\n"
                "**Usage:** `/download <youtube_url>`\n\n"
                "**Example:**\n"
                "`/download https://youtube.com/watch?v=...`"
            )
            return
        
        url = context.args[0]
        if not self._is_youtube_url(url):
            await update.message.reply_text(
                "❌ Please provide a valid YouTube URL.\n\n"
                "**Example:**\n"
                "`/download https://youtube.com/watch?v=...`"
            )
            return
        
        # Process the download
        await self._process_download(update, context, url)
    
    async def download_youtube_audio(self, url: str, chat_id: int) -> Optional[str]:
        """Download YouTube audio using yt-dlp"""
        try:
            # Create temporary directory
            with tempfile.TemporaryDirectory() as temp_dir:
                temp_path = Path(temp_dir)
                
                # yt-dlp configuration for audio
                ydl_opts = {
                    'format': 'bestaudio/best',
                    'outtmpl': str(temp_path / '%(title)s.%(ext)s'),
                    'postprocessors': [{
                        'key': 'FFmpegExtractAudio',
                        'preferredcodec': 'mp3',
                        'preferredquality': '192',
                    }],
                    'quiet': True,
                    'no_warnings': True,
                }
                
                # Download audio
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    title = info.get('title', 'Unknown')
                    
                    # Find the downloaded MP3 file
                    mp3_files = list(temp_path.glob('*.mp3'))
                    if not mp3_files:
                        logger.error("No MP3 file found after download")
                        return None
                    
                    mp3_file = mp3_files[0]
                    logger.info(f"Downloaded: {mp3_file}")
                    
                    return str(mp3_file)
                    
        except Exception as e:
            logger.error(f"Error downloading audio: {e}")
            return None
    
    async def _process_download(self, update: Update, context: ContextTypes.DEFAULT_TYPE, url: str):
        """Process a download request"""
        chat_id = update.message.chat_id
        
        # Send processing message
        processing_msg = await update.message.reply_text(
            "⏳ Processing your YouTube link...\n"
            "Downloading and converting to MP3...\n"
            "This may take a few moments."
        )
        
        try:
            # Create download request
            download_request = DownloadRequestCreateSchema(url=url)
            entity = await DownloadRequestRepository.create(download_request)
            
            # Update status to processing
            entity.status = DownloadStatus.PROCESSING
            await entity.save()
            
            await processing_msg.edit_text(
                "✅ Download request created!\n"
                f"Request ID: `{entity.id}`\n\n"
                "🔄 Downloading audio...",
                parse_mode=ParseMode.MARKDOWN
            )
            
            # Actually download the audio
            audio_file_path = await self.download_youtube_audio(url, chat_id)
            
            if audio_file_path and Path(audio_file_path).exists():
                # Update status to completed
                entity.status = DownloadStatus.COMPLETED
                entity.downloadPaths = [audio_file_path]
                await entity.save()
                
                # Send the audio file
                with open(audio_file_path, 'rb') as audio_file:
                    await context.bot.send_audio(
                        chat_id=chat_id,
                        audio=audio_file,
                        title=f"🎵 {Path(audio_file_path).stem}",
                        performer="YouTube Download",
                        caption="✅ Your music is ready! 🎉"
                    )
                
                await processing_msg.delete()
                
                # Upload to S3 if configured
                try:
                    if self.s3_client:
                        file_name = Path(audio_file_path).name
                        s3_key = f"downloads/{chat_id}/{file_name}"
                        if self.s3_client.upload_file(audio_file_path, s3_key):
                            logger.info(f"Uploaded to S3: {s3_key}")
                except Exception as e:
                    logger.error(f"S3 upload failed: {e}")
                
            else:
                # Download failed
                entity.status = DownloadStatus.FAILED
                await entity.save()
                
                await processing_msg.edit_text(
                    "❌ Download failed!\n\n"
                    "Please try again with a different URL or check if the video is available."
                )
            
        except Exception as e:
            logger.error(f"Error processing download request: {e}")
            await processing_msg.edit_text(
                f"❌ Error processing your request: {str(e)}"
            )
    
    async def handle_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle incoming messages (YouTube URLs)"""
        message_text = update.message.text.strip()
        
        # Check if it's a YouTube URL
        if not self._is_youtube_url(message_text):
            await update.message.reply_text(
                "❌ Please send a valid YouTube URL.\n\n"
                "**Commands:**\n"
                "• `/start` - Welcome message\n"
                "• `/help` - Help and usage\n"
                "• `/api` - API documentation\n"
                "• `/key` - Generate API key\n"
                "• `/download <url>` - Download specific URL\n\n"
                "**Example:**\n"
                "`/download https://youtube.com/watch?v=...`"
            )
            return
        
        # Process the download
        await self._process_download(update, context, message_text)
    
    def _is_youtube_url(self, text: str) -> bool:
        """Check if text is a YouTube URL"""
        youtube_patterns = [
            "youtube.com/watch",
            "youtu.be/",
            "youtube.com/shorts/",
            "m.youtube.com/"
        ]
        return any(pattern in text.lower() for pattern in youtube_patterns)
    
    async def run(self):
        """Run the bot"""
        await self.application.initialize()
        await self.application.start()
        await self.application.updater.start_polling()
        
        logger.info("Bot started successfully!")
        
        # Keep the bot running
        try:
            await asyncio.Event().wait()
        except KeyboardInterrupt:
            logger.info("Bot stopped by user")
        finally:
            await self.application.stop()
            await self.application.shutdown()

async def main():
    """Main function to run the bot"""
    # Create and run bot (token is hardcoded)
    bot = TelegramBot()
    await bot.initialize()
    await bot.run()

if __name__ == "__main__":
    asyncio.run(main())
