# Apple Notes to Notion Importer

A robust Python script that imports exported Apple Notes into a Notion database. The script handles rate limiting, preserves note metadata, and organizes notes by category.

## Features

- 🔄 **Rate Limit Handling**: Automatically handles Notion API rate limits with exponential backoff
- 📁 **Category Organization**: Preserves folder structure as note categories
- 📅 **Date Parsing**: Extracts creation dates from filenames (yyyy-mm-dd format)
- 📝 **Smart Title Detection**: Uses first line as title if appropriate, otherwise uses filename
- 🛡️ **Resilient**: Continues processing even if individual notes fail
- 📊 **Progress Tracking**: Tracks which files have been processed to avoid duplicates
- 🔁 **Resume Capability**: Automatically resumes from where it left off if interrupted
- ⚡ **Smart Skipping**: Only processes new or changed files on subsequent runs

## Prerequisites

- Python 3.7 or higher
- A Notion account with API access
- Exported Apple Notes in Markdown format (Note filenames should be in the format `YYYY-MM-DD-Title of Note.md`, folders will end up becoming Notion categories)
- I recommend Notes Exporter in the macOS App Store

## Setup Instructions

### 1. Clone or Download

Clone this repository or download the files to your local machine.

### 2. Install Dependencies

```bash
pip install -r requirements.txt
```

### 3. Create a Notion Integration

1. Go to [https://www.notion.so/my-integrations](https://www.notion.so/my-integrations)
2. Click "New integration"
3. Give it a name (e.g., "Apple Notes Importer")
4. Select your workspace
5. Click "Submit"
6. Copy the "Internal Integration Token" (starts with `secret_`)

### 4. Create a Notion Database

1. In your Notion workspace, create a new page
2. Add a database (full page database recommended)
3. Configure the database with these properties:

   | Property Name | Property Type | Description                            |
   | ------------- | ------------- | -------------------------------------- |
   | Title         | Title         | The note title (automatically created) |
   | Category      | Multi-select  | The folder/category of the note        |
   | Author        | Rich Text     | The author of the note                 |
   | Creation Date | Date          | When the note was created (optional)   |
   | Status        | Multi-select  | Note status (defaults to "None")       |

4. To get your database ID:
   - Open the database as a full page
   - Copy the URL (it should look like: `https://www.notion.so/username/abc123def456...`)
   - The database ID is the long string of characters after your username and before any query parameters

### 5. Share Database with Integration

1. In your Notion database, click the "Share" button (top right)
2. Click "Invite" and search for your integration name
3. Give it "Can edit" permissions

### 6. Configure Environment Variables

1. Copy the sample environment file:

   ```bash
   cp env.local.sample .env.local
   ```

2. Edit `.env.local` with your actual values:

   ```bash
   # Your Notion integration token
   NOTION_TOKEN=secret_your_actual_token_here

   # Your database ID from step 4
   NOTION_DATABASE_ID=your_actual_database_id_here

   # Path to your exported Apple Notes
   NOTES_FOLDER=/Users/yourusername/path/to/apple/notes/export

   # Your name
   AUTHOR_NAME=Your Actual Name
   ```

### 7. Prepare Your Apple Notes Export

Your notes should be organized like this:

```
Apple Notes Export/
├── Personal/
│   ├── 2023-01-15-Shopping List.md
│   └── 2023-02-20-Vacation Ideas.md
├── Work/
│   ├── 2023-01-10-Meeting Notes.md
│   └── 2023-03-05-Project Planning.md
└── 2023-01-01-Uncategorized Note.md
```

**Note Format Requirements:**

- Files should be in Markdown format (`.md`)
- Filenames should follow the pattern: `yyyy-mm-dd-Title of Note.md`
- The first line of the note can optionally be the title
- Folders represent categories

## Usage

### Run the Import

**Basic Import (recommended for first run):**

```bash
python notion_import.py
```

**Check Progress:**

```bash
python notion_import.py --show-progress
```

**Reset Progress (re-import all notes):**

```bash
python notion_import.py --reset-progress
```

**Use Custom Environment File:**

```bash
python notion_import.py --env-file my-custom.env
```

### What Happens During Import

1. **Progress Check**: The script first checks what files have been processed before
2. **File Scanning**: Scans your notes folder for all `.md` files
3. **Smart Processing**: Only processes files that haven't been imported yet
4. **For each new note**:
   - Extracts the date from the filename
   - Determines the title (from content or filename)
   - Identifies the category from the folder structure
   - Creates a new page in your Notion database
   - Marks the file as processed (saved to `import_progress.json`)
5. **Resilience**: Handles rate limits automatically by waiting and retrying
6. **Logging**: Logs progress and any errors to both console and `notion_import.log`

### Monitoring Progress

The script provides detailed logging:

- Console output shows current progress
- `notion_import.log` file contains detailed logs
- Final summary shows successful vs. failed imports

## API Keys and Tokens Needed

You'll need to obtain these yourself:

1. **Notion Integration Token**

   - Get from: [https://www.notion.so/my-integrations](https://www.notion.so/my-integrations)
   - Starts with `secret_`
   - Required for all API calls

2. **Notion Database ID**
   - Extract from your database URL
   - Long alphanumeric string
   - Identifies which database to import into

## Troubleshooting

### Common Issues

**"Missing required environment variables"**

- Ensure all variables in `.env.local` are set correctly
- Check that the file is named exactly `.env.local`

**"Notes folder does not exist"**

- Verify the `NOTES_FOLDER` path is correct
- Use absolute paths for best results

**"Error creating page: 401"**

- Check your `NOTION_TOKEN` is correct
- Ensure the integration has access to your database

**"Error creating page: 404"**

- Verify your `NOTION_DATABASE_ID` is correct
- Ensure the database exists and is shared with your integration

**Rate Limiting**

- The script handles this automatically
- If you see rate limit messages, just wait - it will continue

### Re-running the Import

**The script is designed for safe re-running:**

- ✅ **Automatic Resume**: Only processes files that haven't been imported yet
- ✅ **No Duplicates**: Tracks processed files in `import_progress.json`
- ✅ **Add New Notes**: Just add new notes to your folder and re-run
- ✅ **Interrupted Imports**: If the script is interrupted, it will resume where it left off

**To re-import everything:**

```bash
python notion_import.py --reset-progress
python notion_import.py
```

**To check what's been processed:**

```bash
python notion_import.py --show-progress
```

## File Structure

```
notion-import/
├── notion_import.py      # Main import script
├── requirements.txt      # Python dependencies
├── env.local.sample     # Sample environment configuration
├── .gitignore           # Git ignore file
├── README.md            # This file
├── notion_import.log    # Generated log file (after running)
└── import_progress.json # Progress tracking file (after running)
```

## Advanced Usage

### Customizing the Import

You can modify the script to:

- Change the database schema (add more properties)
- Modify how titles are extracted
- Change the category logic
- Add additional metadata

### Batch Processing

For large collections:

- The script processes notes sequentially to respect rate limits
- Monitor the log file for progress
- Can be safely interrupted and resumed with no duplicates
- Use `--show-progress` to monitor status during long imports

## Support

If you encounter issues:

1. Check the `notion_import.log` file for detailed error messages
2. Verify your Notion integration has proper permissions
3. Ensure your database schema matches the expected properties
4. Test with a small subset of notes first

## Security Notes

- Keep your `.env.local` file secure and never commit it to version control
- Your Notion token provides access to your workspace
- The script only reads your notes and creates pages in the specified database
