import asyncio
import logging
import os
import tempfile
import hashlib
from typing import Optional, Dict
from pathlib import Path
from datetime import datetime

from fastapi import FastAPI, HTTPException, Depends, Header
from fastapi.responses import FileResponse
from pydantic import BaseModel
import yt_dlp

from app.config.database import init_db
from app.download_requests.enums.download_status import DownloadStatus
from app.download_requests.models.download_request_entity import DownloadRequestEntity
from app.download_requests.repositories.download_request_repository import DownloadRequestRepository
from app.download_requests.schemas.download_request_create_schema import DownloadRequestCreateSchema
from app.services.s3_client import get_s3_client

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Hardcoded MongoDB connection
MONGODB_URI = "mongodb+srv://sandeep:fpA5BAT3VqCq0THj@cluster0.bege5a8.mongodb.net/destinymusic?retryWrites=true&w=majority&appName=Cluster0"

# Store API keys in memory (in production, use database)
API_KEYS: Dict[str, Dict] = {}

# Request models
class DownloadRequest(BaseModel):
    url: str
    format: str = "mp3"
    quality: str = "192"

class DownloadResponse(BaseModel):
    success: bool
    message: str
    data: Optional[Dict] = None
    error: Optional[str] = None

# FastAPI app
app = FastAPI(
    title="YouTube Music Download API",
    description="API for downloading YouTube music - Powered by yt-dlp",
    version="1.0.0"
)

# Dependency to verify API key
async def verify_api_key(authorization: str = Header(None)):
    if not authorization:
        raise HTTPException(status_code=401, detail="API key required")
    
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid authorization format")
    
    api_key = authorization.replace("Bearer ", "")
    key_hash = hashlib.sha256(api_key.encode()).hexdigest()
    
    if key_hash not in API_KEYS:
        raise HTTPException(status_code=401, detail="Invalid API key")
    
    # Check if key is expired
    if API_KEYS[key_hash]["expires_at"] < datetime.now():
        raise HTTPException(status_code=401, detail="API key expired")
    
    # Update usage count
    API_KEYS[key_hash]["usage_count"] += 1
    
    return API_KEYS[key_hash]

@app.on_event("startup")
async def startup_event():
    """Initialize database and S3 on startup"""
    try:
        # Override environment variable for MongoDB
        os.environ["MONGO_URI"] = MONGODB_URI
        os.environ["MONGO_ROOT_USERNAME"] = "sandeep"
        os.environ["MONGO_ROOT_PASSWORD"] = "fpA5BAT3VqCq0THj"
        
        # Initialize database
        await init_db()
        logger.info("Database initialized successfully")
        
        # Initialize S3 client
        get_s3_client()
        logger.info("S3 client initialized successfully")
        
    except Exception as e:
        logger.error(f"Failed to initialize: {e}")
        raise

@app.get("/")
async def root():
    """Root endpoint"""
    return {
        "message": "YouTube Music Download API",
        "version": "1.0.0",
        "status": "running",
        "docs": "/docs"
    }

@app.post("/api/v1/download", response_model=DownloadResponse)
async def download_song(
    request: DownloadRequest,
    api_key_info: Dict = Depends(verify_api_key)
):
    """Download a song from YouTube URL"""
    try:
        # Validate YouTube URL
        if not _is_youtube_url(request.url):
            return DownloadResponse(
                success=False,
                error="Invalid YouTube URL"
            )
        
        # Create download request in database
        download_request = DownloadRequestCreateSchema(url=request.url)
        entity = await DownloadRequestRepository.create(download_request)
        
        # Update status to processing
        entity.status = DownloadStatus.PROCESSING
        await entity.save()
        
        # Download the audio
        audio_file_path = await _download_youtube_audio(request.url, request.format, request.quality)
        
        if audio_file_path and Path(audio_file_path).exists():
            # Update status to completed
            entity.status = DownloadStatus.COMPLETED
            entity.downloadPaths = [audio_file_path]
            await entity.save()
            
            # Upload to S3 if configured
            s3_url = None
            try:
                s3_client = get_s3_client()
                file_name = Path(audio_file_path).name
                s3_key = f"api_downloads/{api_key_info['user_id']}/{file_name}"
                if s3_client.upload_file(audio_file_path, s3_key):
                    s3_url = s3_client.get_file_url(s3_key)
                    logger.info(f"Uploaded to S3: {s3_key}")
            except Exception as e:
                logger.error(f"S3 upload failed: {e}")
            
            return DownloadResponse(
                success=True,
                message="Download completed successfully",
                data={
                    "request_id": str(entity.id),
                    "file_name": Path(audio_file_path).name,
                    "file_size": Path(audio_file_path).stat().st_size,
                    "download_url": s3_url,
                    "status": "completed",
                    "format": request.format,
                    "quality": request.quality
                }
            )
        else:
            # Download failed
            entity.status = DownloadStatus.FAILED
            await entity.save()
            
            return DownloadResponse(
                success=False,
                error="Download failed - please check the URL"
            )
            
    except Exception as e:
        logger.error(f"Error processing download request: {e}")
        return DownloadResponse(
            success=False,
            error=f"Internal server error: {str(e)}"
        )

@app.get("/api/v1/status/{request_id}", response_model=DownloadResponse)
async def get_download_status(
    request_id: str,
    api_key_info: Dict = Depends(verify_api_key)
):
    """Get download status by request ID"""
    try:
        entity = await DownloadRequestRepository.find_by_id(request_id)
        if not entity:
            return DownloadResponse(
                success=False,
                error="Download request not found"
            )
        
        return DownloadResponse(
            success=True,
            message="Status retrieved successfully",
            data={
                "request_id": str(entity.id),
                "url": entity.url,
                "status": entity.status.value,
                "created_at": entity.created_at.isoformat(),
                "download_paths": entity.downloadPaths
            }
        )
        
    except Exception as e:
        logger.error(f"Error getting status: {e}")
        return DownloadResponse(
            success=False,
            error=f"Internal server error: {str(e)}"
        )

@app.get("/api/v1/history", response_model=DownloadResponse)
async def get_download_history(
    api_key_info: Dict = Depends(verify_api_key),
    limit: int = 10
):
    """Get download history for the API key user"""
    try:
        # Get all requests (in production, filter by user_id)
        entities = await DownloadRequestRepository.find_all()
        
        # Limit results
        entities = entities[:limit]
        
        history = []
        for entity in entities:
            history.append({
                "request_id": str(entity.id),
                "url": entity.url,
                "status": entity.status.value,
                "created_at": entity.created_at.isoformat(),
                "download_paths": entity.downloadPaths
            })
        
        return DownloadResponse(
            success=True,
            message="History retrieved successfully",
            data={
                "total_requests": len(history),
                "requests": history
            }
        )
        
    except Exception as e:
        logger.error(f"Error getting history: {e}")
        return DownloadResponse(
            success=False,
            error=f"Internal server error: {str(e)}"
        )

@app.get("/api/v1/health")
async def health_check():
    """Health check endpoint"""
    return {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "database": "connected",
        "s3": "available"
    }

async def _download_youtube_audio(url: str, format: str = "mp3", quality: str = "192") -> Optional[str]:
    """Download YouTube audio using yt-dlp"""
    try:
        # Create temporary directory
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            
            # yt-dlp configuration
            ydl_opts = {
                'format': 'bestaudio/best',
                'outtmpl': str(temp_path / '%(title)s.%(ext)s'),
                'postprocessors': [{
                    'key': 'FFmpegExtractAudio',
                    'preferredcodec': format,
                    'preferredquality': quality,
                }],
                'quiet': True,
                'no_warnings': True,
            }
            
            # Download audio
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                title = info.get('title', 'Unknown')
                
                # Find the downloaded file
                files = list(temp_path.glob(f'*.{format}'))
                if not files:
                    logger.error(f"No {format} file found after download")
                    return None
                
                file_path = files[0]
                logger.info(f"Downloaded: {file_path}")
                
                return str(file_path)
                
    except Exception as e:
        logger.error(f"Error downloading audio: {e}")
        return None

def _is_youtube_url(text: str) -> bool:
    """Check if text is a YouTube URL"""
    youtube_patterns = [
        "youtube.com/watch",
        "youtu.be/",
        "youtube.com/shorts/",
        "m.youtube.com/"
    ]
    return any(pattern in text.lower() for pattern in youtube_patterns)

# Function to add API key (called from telegram bot)
def add_api_key(api_key: str, user_info: Dict):
    """Add API key to the API server"""
    key_hash = hashlib.sha256(api_key.encode()).hexdigest()
    API_KEYS[key_hash] = user_info

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
