-- Duplicate detection: the words read off a picture (see dedup.py), how many distinct
-- ones and the smallest of their hashes, 4 bytes each, big-endian; 0 and NULL when none.
ALTER TABLE signature_media ADD COLUMN words INTEGER NOT NULL DEFAULT 0;
ALTER TABLE signature_media ADD COLUMN sketch BLOB;
