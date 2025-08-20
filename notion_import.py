#!/usr/bin/env python3
"""
Apple Notes to Notion Importer

This script imports exported Apple Notes (in markdown format) into a Notion database.
It handles rate limiting, parses note metadata, and organizes notes by category.
"""

import os
import re
import time
import logging
import argparse
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Set
import json
import hashlib
import mimetypes
import urllib.parse

import requests
from dotenv import load_dotenv


class NotionRateLimitHandler:
    """Handles Notion API rate limiting with exponential backoff."""
    
    def __init__(self, max_retries: int = 5):
        self.max_retries = max_retries
        self.base_delay = 1  # Base delay in seconds
        
    def handle_rate_limit(self, response: requests.Response, attempt: int) -> bool:
        """
        Handle rate limit response. Returns True if should retry, False otherwise.
        """
        if response.status_code == 429:  # Rate limited
            retry_after = response.headers.get('retry-after', self.base_delay * (2 ** attempt))
            try:
                delay = float(retry_after)
            except (ValueError, TypeError):
                delay = self.base_delay * (2 ** attempt)
            
            logging.warning(f"Rate limited. Waiting {delay} seconds before retry {attempt + 1}/{self.max_retries}")
            time.sleep(delay)
            return True
        return False


class MediaHandler:
    """Handles media file detection, upload, and processing for Notion."""
    
    # Supported media types
    IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg', '.bmp'}
    ATTACHMENT_EXTENSIONS = {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx', 
                           '.txt', '.zip', '.rar', '.mp4', '.mov', '.avi', '.mp3', '.wav'}
    
    def __init__(self, headers: Dict[str, str], rate_limiter, logger, create_content_blocks_fn):
        self.headers = headers
        self.rate_limiter = rate_limiter
        self.logger = logger
        self.create_content_blocks = create_content_blocks_fn
    
    def find_media_files(self, note_folder: Path, note_name: str) -> List[Path]:
        """
        Find media files associated with a note.
        Looks in images/ and attachments/ subfolders.
        """
        media_files = []
        
        # Look in images/ subfolder
        images_folder = note_folder / 'images'
        if images_folder.exists():
            for file_path in images_folder.glob('*'):
                if file_path.is_file() and self.is_media_file(file_path):
                    media_files.append(file_path)
        
        # Look in attachments/ subfolder  
        attachments_folder = note_folder / 'attachments'
        if attachments_folder.exists():
            for file_path in attachments_folder.glob('*'):
                if file_path.is_file() and self.is_media_file(file_path):
                    media_files.append(file_path)
        
        return media_files
    
    def is_media_file(self, file_path: Path) -> bool:
        """Check if a file is a supported media type."""
        return file_path.suffix.lower() in (self.IMAGE_EXTENSIONS | self.ATTACHMENT_EXTENSIONS)
    
    def is_image_file(self, file_path: Path) -> bool:
        """Check if a file is an image."""
        return file_path.suffix.lower() in self.IMAGE_EXTENSIONS
    
    def parse_media_references(self, content: str, note_folder: Path) -> List[Tuple[str, Path]]:
        """
        Parse markdown content for media references.
        Returns list of (markdown_reference, file_path) tuples.
        """
        references = []
        
        # Find image references: ![alt](path) or ![alt](path "title")
        image_pattern = r'!\[([^\]]*)\]\(([^)]+)(?:\s+"[^"]*")?\)'
        for match in re.finditer(image_pattern, content):
            alt_text, relative_path = match.groups()
            file_path = (note_folder / relative_path).resolve()
            if file_path.exists():
                references.append((match.group(0), file_path))
        
        # Find link references: [text](path) for attachments
        link_pattern = r'\[([^\]]+)\]\(([^)]+)(?:\s+"[^"]*")?\)'
        for match in re.finditer(link_pattern, content):
            link_text, relative_path = match.groups()
            # Skip URLs (http/https)
            if relative_path.startswith(('http://', 'https://')):
                continue
            file_path = (note_folder / relative_path).resolve()
            if file_path.exists() and self.is_media_file(file_path):
                references.append((match.group(0), file_path))
        
        return references
    
    def upload_file_to_notion(self, file_path: Path) -> Optional[str]:
        """
        Upload a file to Notion using the File Upload API.
        Returns the file_upload_id for use in blocks.
        """
        try:
            # Check file size first (Notion paid plan: up to 5GB)
            file_size = file_path.stat().st_size
            single_part_limit_mb = 5  # Try going back to 5MB for single_part
            max_size_gb = 5  # Paid plan limit
            
            self.logger.info(f"Uploading {file_path.name} ({file_size / (1024*1024):.1f}MB)")
            
            if file_size > single_part_limit_mb * 1024 * 1024:
                part_size = 5 * 1024 * 1024  # 5MB per part
                number_of_parts = max(1, (file_size + part_size - 1) // part_size)
                self.logger.info(f"Using multi_part upload with {number_of_parts} parts")
            
            if file_size > max_size_gb * 1024 * 1024 * 1024:
                self.logger.warning(f"File {file_path.name} is {file_size / (1024*1024*1024):.1f}GB, larger than {max_size_gb}GB limit. Skipping.")
                return None
            
            # Choose upload mode based on file size
            if file_size <= single_part_limit_mb * 1024 * 1024:
                upload_mode = "single_part"
                upload_data = {
                    "filename": file_path.name,
                    "mode": upload_mode
                }
            else:
                upload_mode = "multi_part"
                # For multi_part, calculate number of parts (each part ~5MB)
                part_size = 5 * 1024 * 1024  # 5MB per part
                number_of_parts = max(1, (file_size + part_size - 1) // part_size)  # Ceiling division
                upload_data = {
                    "filename": file_path.name,
                    "mode": upload_mode,
                    "number_of_parts": number_of_parts
                }
            
            for attempt in range(self.rate_limiter.max_retries):
                try:
                    # Create file upload
                    response = requests.post(
                        "https://api.notion.com/v1/file_uploads",
                        headers=self.headers,
                        json=upload_data,
                        timeout=30
                    )
                    
                    if response.status_code == 200:
                        upload_response = response.json()
                        file_upload_id = upload_response.get('id')
                        upload_url = upload_response.get('upload_url')
                        
                        # Debug: log the response structure for multi_part (remove after testing)
                        # if upload_mode == "multi_part":
                        #     self.logger.info(f"Multi_part response keys: {list(upload_response.keys())}")
                        #     self.logger.info(f"Full response: {upload_response}")
                        
                        if not upload_url or not file_upload_id:
                            self.logger.error(f"Missing upload_url or id in response for {file_path.name}")
                            self.logger.error(f"Response keys: {list(upload_response.keys())}")
                            return None
                        
                        # Step 2: Upload file content (handle both single_part and multi_part)
                        if upload_mode == "single_part":
                            with open(file_path, 'rb') as f:
                                # Try without Content-Type header in case it conflicts with multipart
                                upload_headers = {
                                    "Authorization": self.headers["Authorization"],
                                    "Notion-Version": self.headers["Notion-Version"]
                                }
                                files = {'file': (file_path.name, f, mimetypes.guess_type(str(file_path))[0])}
                                upload_content_response = requests.post(upload_url, files=files, headers=upload_headers, timeout=60)
                        else:
                            # For multi_part uploads, we need to include part_number
                            self.logger.info(f"Using multi_part upload for {file_path.name}")
                            with open(file_path, 'rb') as f:
                                upload_headers = {
                                    "Authorization": self.headers["Authorization"],
                                    "Notion-Version": self.headers["Notion-Version"]
                                }
                                files = {'file': (file_path.name, f, mimetypes.guess_type(str(file_path))[0])}
                                
                                # For multi_part, add part_number parameter (starting at 1)
                                params = {'part_number': 1}
                                upload_content_response = requests.post(upload_url, files=files, headers=upload_headers, params=params, timeout=120)
                            
                        self.logger.debug(f"Upload response status: {upload_content_response.status_code}")
                        self.logger.debug(f"Upload response: {upload_content_response.text[:200]}")
                        
                        if upload_content_response.status_code in [200, 201, 204]:
                            self.logger.info(f"Successfully uploaded: {file_path.name}")
                            return file_upload_id
                        else:
                            self.logger.error(f"Failed to upload content for {file_path.name}: {upload_content_response.status_code}")
                            self.logger.error(f"Upload error response: {upload_content_response.text[:200]}")
                            return None
                    
                    elif response.status_code == 429:
                        if self.rate_limiter.handle_rate_limit(response, attempt):
                            continue
                        else:
                            break
                    else:
                        try:
                            error_data = response.json()
                            error_msg = error_data.get('message', 'Unknown error')
                        except:
                            error_msg = response.text[:200] if response.text else "Unknown error"
                        self.logger.error(f"Failed to create file upload for {file_path.name}: {response.status_code} - {error_msg}")
                        return None
                        
                except requests.exceptions.RequestException as e:
                    self.logger.error(f"Network error uploading {file_path.name}: {e}")
                    if attempt < self.rate_limiter.max_retries - 1:
                        time.sleep(self.rate_limiter.base_delay * (2 ** attempt))
                        continue
                    return None
            
            return None
            
        except Exception as e:
            self.logger.error(f"Error uploading file {file_path}: {e}")
            return None
    
    def create_image_block(self, file_upload_id: str, caption: str = "") -> Dict:
        """Create a Notion image block using uploaded file."""
        return {
            "object": "block",
            "type": "image",
            "image": {
                "type": "file_upload",
                "file_upload": {"id": file_upload_id},
                "caption": [{"text": {"content": caption}}] if caption else []
            }
        }
    
    def create_file_block(self, file_upload_id: str, caption: str) -> Dict:
        """Create a Notion file/attachment block using uploaded file."""
        return {
            "object": "block",
            "type": "file",
            "file": {
                "type": "file_upload",
                "file_upload": {"id": file_upload_id},
                "caption": [{"text": {"content": caption}}]
            }
        }
    
    def process_media_in_content(self, content: str, note_folder: Path) -> List[Dict]:
        """
        Process media references in content and return blocks with media inline.
        
        Returns:
            List of blocks (text paragraphs + media blocks in correct order)
        """
        blocks = []
        remaining_content = content
        
        # Find all media references with their positions
        references = self.parse_media_references(content, note_folder)
        
        # Sort by position in content to process in order
        sorted_refs = []
        for markdown_ref, file_path in references:
            pos = remaining_content.find(markdown_ref)
            if pos != -1:
                sorted_refs.append((pos, markdown_ref, file_path))
        
        sorted_refs.sort(key=lambda x: x[0])  # Sort by position
        
        current_pos = 0
        
        for pos, markdown_ref, file_path in sorted_refs:
            # Add text content before this media reference
            text_before = remaining_content[current_pos:pos].strip()
            if text_before:
                text_blocks = self.create_content_blocks(text_before)
                blocks.extend(text_blocks)
            
            # Upload and add media block
            file_upload_id = self.upload_file_to_notion(file_path)
            
            if file_upload_id:
                if self.is_image_file(file_path):
                    # Extract alt text from markdown
                    alt_match = re.match(r'!\[([^\]]*)\]', markdown_ref)
                    alt_text = alt_match.group(1) if alt_match else ""
                    blocks.append(self.create_image_block(file_upload_id, alt_text))
                else:
                    # Extract link text from markdown  
                    link_match = re.match(r'!\[([^\]]*)\]', markdown_ref)
                    link_text = link_match.group(1) if link_match else file_path.name
                    blocks.append(self.create_file_block(file_upload_id, link_text))
            else:
                # If upload failed, keep as text
                self.logger.warning(f"Failed to upload {file_path}, keeping as text")
                blocks.append({
                    "object": "block",
                    "type": "paragraph", 
                    "paragraph": {
                        "rich_text": [{"text": {"content": f"📎 {file_path.name} (upload failed)"}}]
                    }
                })
            
            # Move past this reference
            current_pos = pos + len(markdown_ref)
        
        # Add any remaining content after the last media reference
        remaining_text = remaining_content[current_pos:].strip()
        if remaining_text:
            text_blocks = self.create_content_blocks(remaining_text)
            blocks.extend(text_blocks)
        
        return blocks


class NotionImporter:
    """Main class for importing Apple Notes to Notion."""
    
    def __init__(self, notion_token: str, database_id: str, notes_folder: str, author_name: str):
        self.notion_token = notion_token
        self.database_id = database_id
        self.notes_folder = Path(notes_folder)
        self.author_name = author_name
        self.rate_limiter = NotionRateLimitHandler()
        self.progress_file = Path("import_progress.json")
        
        # Notion API headers
        self.headers = {
            "Authorization": f"Bearer {notion_token}",
            "Content-Type": "application/json",
            "Notion-Version": "2022-06-28"
        }
        
        # Setup logging
        logging.basicConfig(
            level=logging.INFO,
            format='%(asctime)s - %(levelname)s - %(message)s',
            handlers=[
                logging.FileHandler('notion_import.log'),
                logging.StreamHandler()
            ]
        )
        self.logger = logging.getLogger(__name__)
        
        # Load or initialize progress tracking
        self.processed_files = self.load_progress()
        
        # Initialize media handler
        self.media_handler = MediaHandler(self.headers, self.rate_limiter, self.logger, self.create_content_blocks)
        
    def generate_file_hash(self, file_path: Path) -> str:
        """
        Generate a unique hash for a file based on its path and modification time.
        This helps track which files have been processed even if they're moved or renamed.
        """
        try:
            stat = file_path.stat()
            # Include path, size, and modification time for uniqueness
            content = f"{file_path.absolute()}:{stat.st_size}:{stat.st_mtime}"
            return hashlib.md5(content.encode()).hexdigest()
        except Exception as e:
            # Fallback to just the file path
            return hashlib.md5(str(file_path.absolute()).encode()).hexdigest()
    
    def load_progress(self) -> Set[str]:
        """
        Load the set of already processed file hashes from the progress file.
        """
        if self.progress_file.exists():
            try:
                with open(self.progress_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    processed_set = set(data.get('processed_files', []))
                    self.logger.info(f"Loaded progress: {len(processed_set)} files already processed")
                    return processed_set
            except Exception as e:
                self.logger.warning(f"Could not load progress file: {e}. Starting fresh.")
        
        return set()
    
    def save_progress(self):
        """
        Save the current progress to the progress file.
        """
        try:
            progress_data = {
                'processed_files': list(self.processed_files),
                'last_updated': datetime.now().isoformat(),
                'total_processed': len(self.processed_files)
            }
            
            with open(self.progress_file, 'w', encoding='utf-8') as f:
                json.dump(progress_data, f, indent=2)
                
        except Exception as e:
            self.logger.error(f"Could not save progress: {e}")
    
    def mark_file_processed(self, file_path: Path):
        """
        Mark a file as processed by adding its hash to the processed set.
        """
        file_hash = self.generate_file_hash(file_path)
        self.processed_files.add(file_hash)
        self.save_progress()
    
    def is_file_processed(self, file_path: Path) -> bool:
        """
        Check if a file has already been processed.
        """
        file_hash = self.generate_file_hash(file_path)
        return file_hash in self.processed_files
    
    def parse_notion_error(self, response: requests.Response) -> str:
        """
        Parse Notion API error response and return a helpful error message.
        """
        try:
            error_data = response.json()
            
            # Get the main error message
            error_msg = error_data.get('message', 'Unknown error')
            
            # Add specific guidance for common errors
            if 'too many blocks' in error_msg.lower():
                return f"{error_msg} (Note: This note may be too long. Consider splitting it into smaller notes.)"
            elif 'validation failed' in error_msg.lower():
                return f"{error_msg} (Note: Check if your database properties match the script expectations.)"
            elif 'unauthorized' in error_msg.lower():
                return f"{error_msg} (Note: Check your NOTION_TOKEN and database permissions.)"
            elif 'not found' in error_msg.lower():
                return f"{error_msg} (Note: Check your NOTION_DATABASE_ID is correct.)"
            else:
                return error_msg
                
        except Exception:
            # Fallback if we can't parse the JSON
            return response.text[:200] if response.text else "Unknown error occurred"
        
    def parse_note_filename(self, filename: str) -> Tuple[Optional[datetime], Optional[str]]:
        """
        Parse the filename to extract date and title.
        Expected format: yyyy-mm-dd-Title of Note.md
        """
        # Remove .md extension
        name_without_ext = filename.replace('.md', '')
        
        # Regex to match yyyy-mm-dd-Title format
        pattern = r'^(\d{4}-\d{2}-\d{2})-(.+)$'
        match = re.match(pattern, name_without_ext)
        
        if match:
            date_str, title = match.groups()
            try:
                creation_date = datetime.strptime(date_str, '%Y-%m-%d')
                return creation_date, title.replace('-', ' ').strip()
            except ValueError:
                self.logger.warning(f"Invalid date format in filename: {filename}")
                return None, title.replace('-', ' ').strip()
        
        # If pattern doesn't match, try to extract title without date
        return None, name_without_ext.replace('-', ' ').strip()
    
    def parse_note_content(self, file_path: Path) -> Tuple[str, str]:
        """
        Parse the note content to extract title and body.
        The first line might be the title.
        """
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                content = f.read().strip()
            
            if not content:
                return "", ""
            
            lines = content.split('\n')
            first_line = lines[0].strip()
            
            # If first line looks like a title (no markdown formatting, reasonable length)
            if (len(first_line) < 100 and 
                not first_line.startswith('#') and 
                not first_line.startswith('*') and
                not first_line.startswith('-')):
                title = first_line
                body = '\n'.join(lines[1:]).strip()
            else:
                # Use filename-derived title, keep all content as body
                title = ""
                body = content
            
            return title, body
            
        except Exception as e:
            self.logger.error(f"Error reading file {file_path}: {e}")
            return "", ""
    
    def create_content_blocks(self, content: str) -> List[Dict]:
        """
        Create content blocks from text, respecting Notion's limits.
        - Max 2000 characters per block
        - Max 100 blocks per request (conservative limit)
        """
        if not content.strip():
            return []
        
        blocks = []
        # Split by paragraphs first to preserve formatting
        paragraphs = content.split('\n\n')
        
        for paragraph in paragraphs:
            paragraph = paragraph.strip()
            if not paragraph:
                continue
                
            # If paragraph is short enough, use as single block
            if len(paragraph) <= 2000:
                blocks.append({
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [{"text": {"content": paragraph}}]
                    }
                })
            else:
                # Split long paragraphs into chunks
                chunks = [paragraph[i:i+2000] for i in range(0, len(paragraph), 2000)]
                for chunk in chunks:
                    blocks.append({
                        "object": "block",
                        "type": "paragraph",
                        "paragraph": {
                            "rich_text": [{"text": {"content": chunk}}]
                        }
                    })
        
        return blocks
    
    def append_blocks_to_page(self, page_id: str, blocks: List[Dict]) -> bool:
        """
        Append blocks to a page using Notion's append blocks API.
        Handles batching to respect API limits.
        """
        # Notion recommends max 100 blocks per request
        batch_size = 100
        
        for i in range(0, len(blocks), batch_size):
            batch = blocks[i:i + batch_size]
            
            for attempt in range(self.rate_limiter.max_retries):
                try:
                    response = requests.patch(
                        f"https://api.notion.com/v1/blocks/{page_id}/children",
                        headers=self.headers,
                        json={"children": batch},
                        timeout=30
                    )
                    
                    if response.status_code == 200:
                        break  # Success, move to next batch
                    elif response.status_code == 429:
                        if self.rate_limiter.handle_rate_limit(response, attempt):
                            continue
                        else:
                            self.logger.error(f"Max retries exceeded appending blocks to page")
                            return False
                    else:
                        error_msg = self.parse_notion_error(response)
                        self.logger.error(f"Error appending blocks: {response.status_code} - {error_msg}")
                        return False
                        
                except requests.exceptions.RequestException as e:
                    self.logger.error(f"Network error appending blocks: {e}")
                    if attempt < self.rate_limiter.max_retries - 1:
                        time.sleep(self.rate_limiter.base_delay * (2 ** attempt))
                        continue
                    return False
            else:
                # If we exhausted retries for this batch
                return False
        
        return True
    
    def create_notion_page(self, title: str, content: str, category: str, 
                          creation_date: Optional[datetime], author: str, note_path: Optional[Path] = None) -> bool:
        """
        Create a new page in the Notion database with proper content handling.
        """
        # Prepare the page data (without content initially)
        page_data = {
            "parent": {"database_id": self.database_id},
            "properties": {
                "Title": {
                    "title": [{"text": {"content": title}}]
                },
                "Category": {
                    "multi_select": [{"name": category}]
                },
                "Author": {
                    "rich_text": [{"text": {"content": author}}]
                },
                "Status": {
                    "multi_select": [{"name": "None"}]
                }
            }
        }
        
        # Add creation date if available
        if creation_date:
            # Format as date only (YYYY-MM-DD) for Notion
            page_data["properties"]["Creation Date"] = {
                "date": {"start": creation_date.strftime("%Y-%m-%d")}
            }
        
        # Create the page first (without content)
        page_id = None
        for attempt in range(self.rate_limiter.max_retries):
            try:
                response = requests.post(
                    "https://api.notion.com/v1/pages",
                    headers=self.headers,
                    json=page_data,
                    timeout=30
                )
                
                if response.status_code == 200:
                    page_id = response.json().get('id')
                    break
                elif response.status_code == 429:
                    if self.rate_limiter.handle_rate_limit(response, attempt):
                        continue
                    else:
                        self.logger.error(f"Max retries exceeded creating page: {title}")
                        return False
                else:
                    error_msg = self.parse_notion_error(response)
                    self.logger.error(f"Error creating page {title}: {response.status_code} - {error_msg}")
                    return False
                    
            except requests.exceptions.RequestException as e:
                self.logger.error(f"Network error creating page {title}: {e}")
                if attempt < self.rate_limiter.max_retries - 1:
                    time.sleep(self.rate_limiter.base_delay * (2 ** attempt))
                    continue
                return False
        
        if not page_id:
            self.logger.error(f"Failed to get page ID for: {title}")
            return False
        
        # Now add the content if there is any
        if content.strip():
            # Process media in content (returns blocks with media inline)
            note_folder = note_path.parent if note_path else Path('.')
            all_blocks = self.media_handler.process_media_in_content(content, note_folder)
            
            # If no media was found, fall back to regular content processing
            if not all_blocks:
                all_blocks = self.create_content_blocks(content)
            
            if all_blocks:
                if not self.append_blocks_to_page(page_id, all_blocks):
                    self.logger.error(f"Failed to add content to page: {title}")
                    # Page was created but content failed - still consider this a partial success
                    # You might want to implement cleanup here if desired
                    return False
        
        self.logger.info(f"Successfully created page with content: {title}")
        return True
    
    def get_all_notes(self) -> List[Tuple[Path, str]]:
        """
        Get all note files and their categories from the notes folder.
        """
        notes = []
        
        if not self.notes_folder.exists():
            self.logger.error(f"Notes folder does not exist: {self.notes_folder}")
            return notes
        
        # Walk through all folders and subfolders
        for root, dirs, files in os.walk(self.notes_folder):
            root_path = Path(root)
            category = root_path.relative_to(self.notes_folder).name
            
            # If we're in the root notes folder, use "Uncategorized"
            if root_path == self.notes_folder:
                category = "Uncategorized"
            
            for file in files:
                if file.endswith('.md'):
                    file_path = root_path / file
                    notes.append((file_path, category))
        
        return notes
    
    def import_notes(self):
        """
        Main method to import all notes to Notion.
        """
        self.logger.info("Starting Apple Notes import to Notion...")
        
        notes = self.get_all_notes()
        total_notes = len(notes)
        
        if total_notes == 0:
            self.logger.warning("No notes found to import.")
            return
        
        # Filter out already processed notes
        notes_to_process = []
        skipped_count = 0
        
        for note_path, category in notes:
            if self.is_file_processed(note_path):
                skipped_count += 1
                continue
            notes_to_process.append((note_path, category))
        
        remaining_notes = len(notes_to_process)
        
        if remaining_notes == 0:
            self.logger.info(f"All {total_notes} notes have already been processed. Nothing to import.")
            return
        
        self.logger.info(f"Found {total_notes} total notes, {skipped_count} already processed, {remaining_notes} to import")
        
        successful_imports = 0
        failed_imports = 0
        
        for i, (note_path, category) in enumerate(notes_to_process, 1):
            self.logger.info(f"Processing note {i}/{remaining_notes}: {note_path.name}")
            
            # Parse filename for date and title
            file_creation_date, filename_title = self.parse_note_filename(note_path.name)
            
            # Debug logging for date parsing
            if file_creation_date:
                self.logger.info(f"Parsed date from filename {note_path.name}: {file_creation_date.strftime('%Y-%m-%d')}")
            else:
                self.logger.info(f"No date parsed from filename: {note_path.name}")
            
            # Parse content for title and body
            content_title, body = self.parse_note_content(note_path)
            
            # Use content title if available, otherwise use filename title
            final_title = content_title if content_title else filename_title
            if not final_title:
                final_title = note_path.stem  # Fallback to filename without extension
            
            # Create the Notion page
            if self.create_notion_page(
                title=final_title,
                content=body,
                category=category,
                creation_date=file_creation_date,
                author=self.author_name,
                note_path=note_path
            ):
                successful_imports += 1
                # Mark file as processed only after successful import
                self.mark_file_processed(note_path)
                self.logger.info(f"✓ Successfully imported: {final_title}")
            else:
                failed_imports += 1
                self.logger.error(f"✗ Failed to import: {final_title}")
            
            # Small delay between requests to be respectful
            time.sleep(0.5)
        
        total_processed = len(self.processed_files)
        self.logger.info(f"Import session completed! Successfully imported: {successful_imports}, Failed: {failed_imports}")
        self.logger.info(f"Total files processed across all sessions: {total_processed}")
    
    def reset_progress(self):
        """
        Reset the progress tracking. Use this if you want to re-import all notes.
        """
        if self.progress_file.exists():
            self.progress_file.unlink()
        self.processed_files = set()
        self.logger.info("Progress tracking has been reset. All notes will be imported on next run.")
    
    def show_progress_stats(self):
        """
        Display current progress statistics.
        """
        total_notes = len(self.get_all_notes())
        processed_count = len(self.processed_files)
        remaining = total_notes - processed_count
        
        self.logger.info(f"Progress Statistics:")
        self.logger.info(f"  Total notes found: {total_notes}")
        self.logger.info(f"  Already processed: {processed_count}")
        self.logger.info(f"  Remaining to process: {remaining}")
        
        if self.progress_file.exists():
            try:
                with open(self.progress_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    last_updated = data.get('last_updated', 'Unknown')
                    self.logger.info(f"  Last updated: {last_updated}")
            except Exception:
                pass
    
    def find_existing_page_by_title(self, title: str) -> Optional[str]:
        """
        Find an existing page in the database by title.
        Returns the page ID if found, None otherwise.
        """
        try:
            # Query the database for pages with this title
            query_data = {
                "filter": {
                    "property": "Title",
                    "title": {
                        "equals": title
                    }
                }
            }
            
            response = requests.post(
                f"https://api.notion.com/v1/databases/{self.database_id}/query",
                headers=self.headers,
                json=query_data,
                timeout=30
            )
            
            if response.status_code == 200:
                results = response.json().get('results', [])
                if results:
                    return results[0]['id']  # Return first match
            else:
                self.logger.error(f"Error querying database: {response.status_code} - {response.text}")
        
        except Exception as e:
            self.logger.error(f"Error finding page by title '{title}': {e}")
        
        return None
    
    def update_existing_page_with_media(self, note_path: Path, title: str, content: str) -> bool:
        """
        Update an existing Notion page with media if it has any.
        Returns True if update was successful or no media found.
        """
        # Check if this note has media
        note_folder = note_path.parent
        all_blocks = self.media_handler.process_media_in_content(content, note_folder)
        
        # Extract only media blocks (not text blocks) for updating existing pages
        media_blocks = [block for block in all_blocks if block.get('type') in ['image', 'file']]
        
        if not media_blocks:
            self.logger.debug(f"No media found in note: {title}")
            return True  # No media to add
        
        # Find the existing page
        page_id = self.find_existing_page_by_title(title)
        if not page_id:
            self.logger.warning(f"Could not find existing page for: {title}")
            return False
        
        # Add media blocks to the existing page
        if self.append_blocks_to_page(page_id, media_blocks):
            self.logger.info(f"✓ Added {len(media_blocks)} media items to existing page: {title}")
            return True
        else:
            self.logger.error(f"Failed to add media to existing page: {title}")
            return False
    
    def update_processed_notes_with_media(self):
        """
        Go through all processed notes and add missing media to existing pages.
        """
        self.logger.info("Starting media update for already processed notes...")
        
        notes = self.get_all_notes()
        processed_notes = []
        
        # Filter to only processed notes
        for note_path, category in notes:
            if self.is_file_processed(note_path):
                processed_notes.append((note_path, category))
        
        if not processed_notes:
            self.logger.info("No processed notes found for media update.")
            return
        
        self.logger.info(f"Found {len(processed_notes)} processed notes to check for media")
        
        updated_count = 0
        failed_count = 0
        
        for i, (note_path, category) in enumerate(processed_notes, 1):
            self.logger.info(f"Checking note {i}/{len(processed_notes)}: {note_path.name}")
            
            # Parse the note
            file_creation_date, filename_title = self.parse_note_filename(note_path.name)
            content_title, body = self.parse_note_content(note_path)
            final_title = content_title if content_title else filename_title
            if not final_title:
                final_title = note_path.stem
            
            # Update with media
            if self.update_existing_page_with_media(note_path, final_title, body):
                updated_count += 1
            else:
                failed_count += 1
            
            # Small delay to be respectful
            time.sleep(0.5)
        
        self.logger.info(f"Media update completed! Updated: {updated_count}, Failed: {failed_count}")


def main():
    """Main function to run the importer."""
    # Parse command line arguments
    parser = argparse.ArgumentParser(description='Import Apple Notes to Notion')
    parser.add_argument('--reset-progress', action='store_true', 
                       help='Reset progress tracking and re-import all notes')
    parser.add_argument('--show-progress', action='store_true',
                       help='Show current progress statistics')
    parser.add_argument('--update-media', action='store_true',
                       help='Update already processed notes with missing media')
    parser.add_argument('--env-file', default='.env.local',
                       help='Path to environment file (default: .env.local)')
    
    args = parser.parse_args()
    
    # Load environment variables
    load_dotenv(args.env_file)
    
    # Get required environment variables
    notion_token = os.getenv('NOTION_TOKEN')
    database_id = os.getenv('NOTION_DATABASE_ID')
    notes_folder = os.getenv('NOTES_FOLDER')
    author_name = os.getenv('AUTHOR_NAME')
    
    # Validate environment variables
    if not all([notion_token, database_id, notes_folder, author_name]):
        print("Error: Missing required environment variables.")
        print(f"Please ensure the following are set in your {args.env_file} file:")
        print("- NOTION_TOKEN")
        print("- NOTION_DATABASE_ID")
        print("- NOTES_FOLDER")
        print("- AUTHOR_NAME")
        return 1
    
    # Create the importer
    importer = NotionImporter(notion_token, database_id, notes_folder, author_name)
    
    # Handle command line options
    if args.reset_progress:
        importer.reset_progress()
        print("Progress has been reset. Run the script again to import all notes.")
        return 0
    
    if args.show_progress:
        importer.show_progress_stats()
        return 0
    
    if args.update_media:
        importer.update_processed_notes_with_media()
        return 0
    
    # Run the import
    importer.import_notes()
    
    return 0


if __name__ == "__main__":
    exit(main())
