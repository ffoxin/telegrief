-- Duplicate detection: the words read off a picture (see dedup.py), how many distinct
-- ones and the smallest of their hashes, 4 bytes each, big-endian; 0 and NULL when none.
ALTER TABLE signature_media ADD COLUMN words INTEGER NOT NULL DEFAULT 0;
ALTER TABLE signature_media ADD COLUMN sketch BLOB;

-- Search index: 1 when duplicate detection read the pictures before delivery and gave
-- media_text, so the indexer does not read them again.
ALTER TABLE post_index ADD COLUMN pictures_read INTEGER NOT NULL DEFAULT 0;
