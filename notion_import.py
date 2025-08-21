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
        
        if references:
            self.logger.info(f"Found {len(references)} media references to process")
        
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
                    # Extract alt text from markdown: ![alt](path)
                    alt_match = re.match(r'!\[([^\]]*)\]', markdown_ref)
                    alt_text = alt_match.group(1) if alt_match else ""
                    blocks.append(self.create_image_block(file_upload_id, alt_text))
                    self.logger.info(f"✓ Replaced image reference with uploaded image: {file_path.name}")
                else:
                    # Extract link text from markdown: [text](path) for attachments
                    link_match = re.match(r'\[([^\]]+)\]', markdown_ref)
                    link_text = link_match.group(1) if link_match else file_path.name
                    blocks.append(self.create_file_block(file_upload_id, link_text))
                    self.logger.info(f"✓ Replaced file reference with uploaded file: {file_path.name}")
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
        The first line might be the title. If it's a markdown header, extract it properly.
        """
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                content = f.read().strip()
            
            if not content:
                return "", ""
            
            lines = content.split('\n')
            first_line = lines[0].strip()
            
            # Check if first line is a markdown header (# Title)
            if first_line.startswith('#'):
                # Extract title from markdown header, remove the # symbols
                title = first_line.lstrip('#').strip()
                # Remove the title line from body content
                body = '\n'.join(lines[1:]).strip()
                self.logger.debug(f"Extracted markdown header title: '{title}'")
            elif (len(first_line) < 100 and 
                  not first_line.startswith('*') and
                  not first_line.startswith('-') and
                  not first_line.startswith('[')):
                # If first line looks like a plain title (no markdown formatting, reasonable length)
                title = first_line
                # Remove the title line from body content
                body = '\n'.join(lines[1:]).strip()
                self.logger.debug(f"Extracted plain text title: '{title}'")
            else:
                # Use filename-derived title, keep all content as body
                title = ""
                body = content
                self.logger.debug(f"No title extracted, keeping all content as body")
            
            # Debug: check if body still contains the title (including variations)
            if title and body:
                body_lines = body.split('\n')
                lines_to_remove = []
                
                for i, line in enumerate(body_lines):
                    line_stripped = line.strip()
                    
                    # Check for exact match
                    if line_stripped == title:
                        lines_to_remove.append(i)
                        self.logger.debug(f"Found exact title match on line {i+1}: '{line_stripped}'")
                        continue
                    
                    # Check for markdown header version
                    if line_stripped == f"# {title}":
                        lines_to_remove.append(i)
                        self.logger.debug(f"Found markdown header title on line {i+1}: '{line_stripped}'")
                        continue
                    
                    # Check for bold version (remove ** markers)
                    bold_title = f"**{title}**"
                    if line_stripped == bold_title:
                        lines_to_remove.append(i)
                        self.logger.debug(f"Found bold title on line {i+1}: '{line_stripped}'")
                        continue
                    
                    # Check for italic version (remove * markers)
                    italic_title = f"*{title}*"
                    if line_stripped == italic_title:
                        lines_to_remove.append(i)
                        self.logger.debug(f"Found italic title on line {i+1}: '{line_stripped}'")
                        continue
                
                # Remove the identified lines (in reverse order to maintain indices)
                if lines_to_remove:
                    self.logger.info(f"Removing {len(lines_to_remove)} duplicate title lines from body")
                    for i in reversed(lines_to_remove):
                        del body_lines[i]
                    body = '\n'.join(body_lines).strip()
            
            return title, body
            
        except Exception as e:
            self.logger.error(f"Error reading file {file_path}: {e}")
            return "", ""
    
    def create_content_blocks(self, content: str) -> List[Dict]:
        """
        Create content blocks from markdown content, properly handling markdown formatting.
        - Max 2000 characters per block
        - Max 100 blocks per request (conservative limit)
        - Converts markdown to appropriate Notion block types
        """
        if not content.strip():
            return []
        
        blocks = []
        lines = content.split('\n')
        current_paragraph = []
        current_table = []
        in_table = False
        
        for line in lines:
            line = line.strip()
            
            # Check if this line starts a table
            if '|' in line and not in_table:
                # Check if this looks like a table row
                if self._looks_like_table_row(line):
                    # Process any accumulated paragraph first
                    if current_paragraph:
                        paragraph_text = '\n'.join(current_paragraph)
                        block = self._create_block_from_markdown(paragraph_text)
                        if block:
                            blocks.append(block)
                        current_paragraph = []
                    
                    # Start collecting table
                    in_table = True
                    current_table = [line]
                    continue
            
            # If we're in a table, collect table lines
            if in_table:
                if '|' in line:
                    current_table.append(line)
                else:
                    # End of table, process it
                    if current_table:
                        table_text = '\n'.join(current_table)
                        block = self._create_table_block(table_text)
                        if block:
                            blocks.append(block)
                        current_table = []
                    in_table = False
                    
                    # Start new paragraph with this line
                    if line:
                        current_paragraph = [line]
                    continue
            
            # Empty line indicates paragraph break
            if not line:
                if current_paragraph:
                    paragraph_text = '\n'.join(current_paragraph)
                    block = self._create_block_from_markdown(paragraph_text)
                    if block:
                        blocks.append(block)
                    current_paragraph = []
                continue
            
            # Check if this line is a list item
            if (re.match(r'^\d+\. ', line) or 
                line.startswith(('- ', '* ', '+ ')) or
                line.startswith('#')):
                # Process any accumulated paragraph first
                if current_paragraph:
                    paragraph_text = '\n'.join(current_paragraph)
                    block = self._create_block_from_markdown(paragraph_text)
                    if block:
                        blocks.append(block)
                    current_paragraph = []
                
                # Process this line as a separate block
                block = self._create_block_from_markdown(line)
                if block:
                    blocks.append(block)
            else:
                # Add to current paragraph
                current_paragraph.append(line)
        
        # Process any remaining content
        if current_table:
            table_text = '\n'.join(current_table)
            block = self._create_table_block(table_text)
            if block:
                blocks.append(block)
        elif current_paragraph:
            paragraph_text = '\n'.join(current_paragraph)
            block = self._create_block_from_markdown(paragraph_text)
            if block:
                blocks.append(block)
        
        return blocks
    
    def _create_block_from_markdown(self, paragraph: str) -> Optional[Dict]:
        """
        Create appropriate Notion block based on markdown content.
        """
        # Handle headers
        if paragraph.startswith('#'):
            level = len(paragraph) - len(paragraph.lstrip('#'))
            text = paragraph.lstrip('#').strip()
            
            # Notion supports heading_1, heading_2, heading_3
            if level == 1:
                block_type = "heading_1"
            elif level == 2:
                block_type = "heading_2"
            else:
                block_type = "heading_3"
            
            rich_text = self._parse_rich_text(text)
            if not rich_text or not rich_text[0].get('text', {}).get('content'):
                # Skip empty headers
                return None
            
            return {
                "object": "block",
                "type": block_type,
                block_type: {
                    "rich_text": rich_text
                }
            }
        
        # Handle bullet lists
        elif paragraph.startswith(('- ', '* ', '+ ')):
            text = paragraph[2:].strip()
            rich_text = self._parse_rich_text(text)
            if not rich_text or not rich_text[0].get('text', {}).get('content'):
                # Skip empty list items
                return None
            
            return {
                "object": "block",
                "type": "bulleted_list_item",
                "bulleted_list_item": {
                    "rich_text": rich_text
                }
            }
        
        # Handle numbered lists
        elif re.match(r'^\d+\. ', paragraph):
            text = re.sub(r'^\d+\. ', '', paragraph).strip()
            rich_text = self._parse_rich_text(text)
            if not rich_text or not rich_text[0].get('text', {}).get('content'):
                # Skip empty list items
                return None
            
            return {
                "object": "block",
                "type": "numbered_list_item",
                "numbered_list_item": {
                    "rich_text": rich_text
                }
            }
        
        # Handle code blocks
        elif paragraph.startswith('```') and paragraph.endswith('```'):
            # Extract language and code
            lines = paragraph.split('\n')
            first_line = lines[0][3:].strip()  # Remove ``` and get language
            code_content = '\n'.join(lines[1:-1])  # Remove first and last lines
            
            return {
                "object": "block",
                "type": "code",
                "code": {
                    "rich_text": [{"text": {"content": code_content}}],
                    "language": first_line if first_line else "plain text"
                }
            }
        
        # Handle tables
        elif self._is_table_content(paragraph):
            return self._create_table_block(paragraph)
        
        # Handle blockquotes
        elif paragraph.startswith('>'):
            text = paragraph.lstrip('>').strip()
            rich_text = self._parse_rich_text(text)
            if not rich_text or not rich_text[0].get('text', {}).get('content'):
                # Skip empty quotes
                return None
            
            return {
                "object": "block",
                "type": "quote",
                "quote": {
                    "rich_text": rich_text
                }
            }
        
        # Default: regular paragraph with markdown formatting
        else:
            # Handle long paragraphs by chunking them
            if len(paragraph) <= 2000:
                rich_text = self._parse_rich_text(paragraph)
                if not rich_text or not rich_text[0].get('text', {}).get('content'):
                    # Skip empty paragraphs
                    return None
                
                return {
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": rich_text
                    }
                }
            else:
                # For very long paragraphs, create a plain text block
                # (Notion doesn't handle very long rich text well)
                return {
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [{"text": {"content": paragraph[:2000]}}]
                    }
                }
    
    def _parse_rich_text(self, text: str) -> List[Dict]:
        """
        Parse markdown text into Notion rich text format.
        Handles basic formatting: **bold**, *italic*, `code`, [links](url)
        """
        if not text:
            return [{"text": {"content": ""}}]
        
        try:
            # Simple markdown parsing for basic formatting
            rich_text = []
            current_pos = 0
            
            # Find all markdown patterns
            patterns = [
                (r'\*\*(.*?)\*\*', 'bold'),      # **bold**
                (r'\*(.*?)\*', 'italic'),        # *italic*
                (r'`(.*?)`', 'code'),            # `code`
                (r'\[([^\]]+)\]\(([^)]+)\)', 'link')  # [text](url)
            ]
            
            # Sort matches by position
            matches = []
            for pattern, format_type in patterns:
                for match in re.finditer(pattern, text):
                    matches.append((match.start(), match.end(), match, format_type))
            
            matches.sort(key=lambda x: x[0])
            
            for start, end, match, format_type in matches:
                # Add text before this match
                if start > current_pos:
                    plain_text = text[current_pos:start]
                    if plain_text.strip():  # Only add non-empty text
                        rich_text.append({"text": {"content": plain_text}})
                
                # Add the formatted text
                if format_type == 'bold':
                    rich_text.append({
                        "text": {"content": match.group(1)},
                        "annotations": {"bold": True}
                    })
                elif format_type == 'italic':
                    rich_text.append({
                        "text": {"content": match.group(1)},
                        "annotations": {"italic": True}
                    })
                elif format_type == 'code':
                    rich_text.append({
                        "text": {"content": match.group(1)},
                        "annotations": {"code": True}
                    })
                elif format_type == 'link':
                    rich_text.append({
                        "text": {"content": match.group(1)},
                        "type": "mention",
                        "mention": {
                            "type": "link",
                            "link": {"url": match.group(2)}
                        }
                    })
                
                current_pos = end
            
            # Add any remaining text
            if current_pos < len(text):
                plain_text = text[current_pos:]
                if plain_text.strip():  # Only add non-empty text
                    rich_text.append({"text": {"content": plain_text}})
            
            # Filter out any empty rich text objects
            filtered_rich_text = []
            for rt in rich_text:
                if rt.get('text', {}).get('content', '').strip():
                    filtered_rich_text.append(rt)
            
                    return filtered_rich_text if filtered_rich_text else [{"text": {"content": text}}]
            
        except Exception as e:
            # Fallback to simple text if parsing fails
            self.logger.warning(f"Rich text parsing failed for text: {text[:50]}... Error: {e}")
            return [{"text": {"content": text}}]
    
    def _looks_like_table_row(self, line: str) -> bool:
        """
        Check if a single line looks like a table row.
        """
        # Must contain pipe character
        if '|' not in line:
            return False
        
        # Count pipe separators
        pipe_count = line.count('|')
        if pipe_count < 2:  # Need at least 2 pipes for a table
            return False
        
        # Check if it's not just a separator line
        content = line.replace('|', '').replace('-', '').replace(':', '').replace(' ', '')
        if not content:
            return False
        
        return True
    
    def _is_table_content(self, content: str) -> bool:
        """
        Check if content represents a markdown table.
        """
        lines = content.split('\n')
        if len(lines) < 2:
            return False
        
        # Check if we have at least one data row and one separator row
        has_data_row = False
        has_separator = False
        
        for line in lines:
            line = line.strip()
            if not line:
                continue
            
            # Check for separator row (contains | and -)
            if '|' in line and '-' in line and ':' in line:
                has_separator = True
            # Check for data row (contains | but not just separators)
            elif '|' in line and not line.replace('|', '').replace('-', '').replace(':', '').replace(' ', '').strip():
                has_separator = True
            elif '|' in line:
                has_data_row = True
        
        return has_data_row and has_separator
    
    def _create_table_block(self, table_content: str) -> Optional[Dict]:
        """
        Create a Notion table block from markdown table content.
        """
        try:
            lines = [line.strip() for line in table_content.split('\n') if line.strip()]
            
            # Parse table structure
            table_data = []
            headers = []
            
            for line in lines:
                # Skip separator lines (containing only |, -, :, and spaces)
                if line.replace('|', '').replace('-', '').replace(':', '').replace(' ', '').strip() == '':
                    continue
                
                # Parse row
                cells = [cell.strip() for cell in line.split('|')]
                # Remove empty cells at start/end if they exist
                if cells and not cells[0]:
                    cells = cells[1:]
                if cells and not cells[-1]:
                    cells = cells[:-1]
                
                if not headers:
                    headers = cells
                else:
                    table_data.append(cells)
            
            if not headers or not table_data:
                return None
            
            # Create table block
            table_block = {
                "object": "block",
                "type": "table",
                "table": {
                    "table_width": len(headers),
                    "has_column_header": True,
                    "has_row_header": False,
                    "children": []
                }
            }
            
            # Add header row
            header_row = {
                "object": "block",
                "type": "table_row",
                "table_row": {
                    "cells": [[{"text": {"content": cell}}] for cell in headers]
                }
            }
            table_block["table"]["children"].append(header_row)
            
            # Add data rows
            for row in table_data:
                # Pad row if it's shorter than headers
                while len(row) < len(headers):
                    row.append("")
                
                row_block = {
                    "object": "block",
                    "type": "table_row",
                    "table_row": {
                        "cells": [[{"text": {"content": cell}}] for cell in row[:len(headers)]]
                    }
                }
                table_block["table"]["children"].append(row_block)
            
            return table_block
            
        except Exception as e:
            self.logger.warning(f"Failed to create table block: {e}")
            return None
    
    def _create_simple_text_blocks(self, content: str) -> List[Dict]:
        """
        Create simple text blocks without any markdown parsing.
        Used as a fallback when rich text parsing fails.
        """
        if not content.strip():
            return []
        
        blocks = []
        lines = content.split('\n')
        
        for line in lines:
            line = line.strip()
            if not line:
                continue
            
            # Strip basic markdown formatting for fallback
            clean_line = line
            # Remove **bold** and *italic*
            clean_line = re.sub(r'\*\*(.*?)\*\*', r'\1', clean_line)
            clean_line = re.sub(r'\*(.*?)\*', r'\1', clean_line)
            # Remove `code`
            clean_line = re.sub(r'`(.*?)`', r'\1', clean_line)
            # Remove # headers
            clean_line = re.sub(r'^#+\s*', '', clean_line)
            
            if clean_line.strip():
                # Create simple paragraph block
                blocks.append({
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [{"text": {"content": clean_line}}]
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
            
            # Filter out any None blocks
            batch = [block for block in batch if block is not None]
            
            if not batch:
                self.logger.warning("Skipping empty batch")
                continue
            
            # Debug: log the first few blocks in the batch
            if i == 0:  # Only log for the first batch
                self.logger.info(f"First batch contains {len(batch)} blocks")
                for j, block in enumerate(batch[:3]):  # Log first 3 blocks
                    self.logger.info(f"Block {j}: {block.get('type', 'unknown')} - {str(block)[:200]}...")
            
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
                        # Log the response body for debugging
                        try:
                            error_details = response.json()
                            self.logger.error(f"Error details: {error_details}")
                        except:
                            self.logger.error(f"Response text: {response.text[:500]}")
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
                          creation_date: Optional[datetime], note_path: Optional[Path] = None) -> bool:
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
            
            # Filter out None blocks
            all_blocks = [block for block in all_blocks if block is not None]
            
            if all_blocks:
                self.logger.info(f"Adding {len(all_blocks)} content blocks to page")
                if not self.append_blocks_to_page(page_id, all_blocks):
                    self.logger.error(f"Failed to add content to page: {title}")
                    # Try fallback with simple text blocks
                    self.logger.info(f"Trying fallback with simple text blocks for: {title}")
                    simple_blocks = self._create_simple_text_blocks(content)
                    if simple_blocks and self.append_blocks_to_page(page_id, simple_blocks):
                        self.logger.info(f"✓ Fallback succeeded for: {title}")
                        return True
                    else:
                        self.logger.error(f"Fallback also failed for: {title}")
                        # Page was created but content failed - still consider this a partial success
                        # You might want to implement cleanup here if desired
                        return False
            else:
                self.logger.warning(f"No valid content blocks created for: {title}")
        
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
            
            # Debug: log what was extracted
            if content_title:
                self.logger.info(f"Extracted title from content: '{content_title}'")
            else:
                self.logger.info(f"No title extracted from content, using filename: '{filename_title}'")
            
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
    
    def find_notes_with_tables(self) -> List[Tuple[Path, str]]:
        """
        Find all notes that contain tables in their content.
        Returns list of (note_path, category) tuples.
        """
        self.logger.info("Scanning for notes containing tables...")
        
        notes = self.get_all_notes()
        notes_with_tables = []
        
        for note_path, category in notes:
            try:
                with open(note_path, 'r', encoding='utf-8') as f:
                    content = f.read()
                
                # Check if content contains table markers
                if '|' in content:
                    # More detailed check for table structure
                    lines = content.split('\n')
                    table_lines = 0
                    for line in lines:
                        if '|' in line and self._looks_like_table_row(line.strip()):
                            table_lines += 1
                    
                    if table_lines >= 2:  # At least 2 table-like lines
                        notes_with_tables.append((note_path, category))
                        self.logger.info(f"Found table in: {note_path.name}")
                        
            except Exception as e:
                self.logger.warning(f"Error reading {note_path}: {e}")
        
        self.logger.info(f"Found {len(notes_with_tables)} notes containing tables")
        return notes_with_tables
    
    def reimport_notes_with_tables(self):
        """
        Re-import only notes that contain tables to fix table formatting.
        """
        self.logger.info("Starting table re-import for notes containing tables...")
        
        notes_with_tables = self.find_notes_with_tables()
        
        if not notes_with_tables:
            self.logger.info("No notes with tables found.")
            return
        
        # Filter to only processed notes (we only want to re-import existing ones)
        processed_notes_with_tables = []
        for note_path, category in notes_with_tables:
            if self.is_file_processed(note_path):
                processed_notes_with_tables.append((note_path, category))
        
        if not processed_notes_with_tables:
            self.logger.info("No processed notes with tables found for re-import.")
            return
        
        self.logger.info(f"Found {len(processed_notes_with_tables)} processed notes with tables to re-import")
        
        successful_reimports = 0
        failed_reimports = 0
        
        for i, (note_path, category) in enumerate(processed_notes_with_tables, 1):
            self.logger.info(f"Re-importing note {i}/{len(processed_notes_with_tables)}: {note_path.name}")
            
            # Parse filename for date and title
            file_creation_date, filename_title = self.parse_note_filename(note_path.name)
            
            # Parse content for title and body
            content_title, body = self.parse_note_content(note_path)
            
            # Debug: log what was extracted
            if content_title:
                self.logger.info(f"Extracted title from content: '{content_title}'")
            else:
                self.logger.info(f"No title extracted from content, using filename: '{filename_title}'")
            
            # Use content title if available, otherwise use filename title
            final_title = content_title if content_title else filename_title
            if not final_title:
                final_title = note_path.stem
            
            # Find the existing page
            page_id = self.find_existing_page_by_title(final_title)
            if not page_id:
                self.logger.warning(f"Could not find existing page for: {final_title}")
                failed_reimports += 1
                continue
            
            # Delete existing content and re-add with proper table formatting
            if self._replace_page_content(page_id, body):
                successful_reimports += 1
                self.logger.info(f"✓ Successfully re-imported with tables: {final_title}")
            else:
                failed_reimports += 1
                self.logger.error(f"✗ Failed to re-import: {final_title}")
            
            # Small delay between requests
            time.sleep(0.5)
        
        self.logger.info(f"Table re-import completed! Successfully re-imported: {successful_reimports}, Failed: {failed_reimports}")
    
    def _replace_page_content(self, page_id: str, content: str) -> bool:
        """
        Replace all content in an existing page with new content.
        """
        try:
            # First, get all existing blocks
            response = requests.get(
                f"https://api.notion.com/v1/blocks/{page_id}/children",
                headers=self.headers,
                timeout=30
            )
            
            if response.status_code != 200:
                self.logger.error(f"Failed to get existing blocks: {response.status_code}")
                return False
            
            existing_blocks = response.json().get('results', [])
            
            # Delete all existing blocks
            for block in existing_blocks:
                block_id = block['id']
                delete_response = requests.delete(
                    f"https://api.notion.com/v1/blocks/{block_id}",
                    headers=self.headers,
                    timeout=30
                )
                
                if delete_response.status_code != 200:
                    self.logger.warning(f"Failed to delete block {block_id}: {delete_response.status_code}")
            
            # Add new content with proper table formatting
            if content.strip():
                all_blocks = self.create_content_blocks(content)
                all_blocks = [block for block in all_blocks if block is not None]
                
                if all_blocks:
                    self.logger.info(f"Adding {len(all_blocks)} content blocks to page")
                    return self.append_blocks_to_page(page_id, all_blocks)
            
            return True
            
        except Exception as e:
            self.logger.error(f"Error replacing page content: {e}")
            return False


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
    parser.add_argument('--reimport-tables', action='store_true',
                       help='Re-import notes containing tables to fix table formatting')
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
    
    if args.reimport_tables:
        importer.reimport_notes_with_tables()
        return 0
    
    # Run the import
    importer.import_notes()
    
    return 0


if __name__ == "__main__":
    exit(main())
