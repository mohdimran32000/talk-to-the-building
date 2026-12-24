-- Migration 026: buildings — one account can hold several buildings, and search can be
-- limited to the ones a chat has ticked.
--
-- WHAT IT ADDS
--   1. `buildings` (user_id, id, name, is_default), PRIMARY KEY (user_id, id). RLS: a user
--      reads only their own rows; writes go through the service role (which bypasses RLS).
--      At most one default building per user (partial unique index).
--   2. Every user who already owns any row gets one building, ('default', 'Default', true).
--   3. A `building` label on documents, document_chunks, structured_data and table_cards:
--      text NOT NULL, FOREIGN KEY (user_id, building) REFERENCES buildings (user_id, id)
--      ON UPDATE CASCADE — renaming a building's id relabels every row that carries it.
--      Rows with a NULL user_id (scope = 'global') skip the key: a composite foreign key
--      is MATCH SIMPLE, so a NULL in any of its columns means "not checked".
--      ON DELETE is left at NO ACTION on purpose: a building that still labels any row
--      cannot be deleted. (NO ACTION, not RESTRICT, so deleting a whole user still works:
--      the auth.users cascade removes the user's rows in the same statement.)
--   4. BEFORE INSERT triggers that fill a NULL label:
--        documents        -> the writer's default building (created first if they have
--                            none); a scope = 'global' document with no label is refused
--                            with 'global document needs a building'.
--        document_chunks,
--        structured_data  -> the parent document's label (document_id).
--        table_cards      -> the label of the structured_data row with the same
--                            (user_id, table_name), else the user's default building.
--      So a writer that knows nothing about buildings keeps working unchanged.
--   5. `threads.buildings text[] NOT NULL DEFAULT '{}'` — the buildings a chat has ticked.
--      Existing threads are back-filled to '{default}' (the only building that exists).
--   6. match_document_chunks_with_filters and match_document_chunks_hybrid gain a last
--      parameter `match_buildings text[] DEFAULT NULL`. NULL = no narrowing, so every
--      existing caller (which never passes it) gets exactly the results it got before.
--
-- HOW THE EXISTING ROWS ARE LABELLED — read before changing step 3.
--   The column is added WITH a constant default of 'default' and that default is then
--   dropped. On Postgres 11+ a constant default is stored in the catalogue, not written
--   into each row, so this labels every existing row without rewriting the table. An
--   explicit `UPDATE ... SET building = ...` would give the same values, but every
--   updated document_chunks row would also be re-inserted into the HNSW vector index —
--   for large accounts, minutes of index work and a bloated table for nothing.
--   The result is still the back-fill the design asks for, because at that point the
--   ONLY building any user has is 'default' (step 2 just created it): each document gets
--   its user's default, and each chunk / structured_data row gets its document's label.
--   Step 3c PROVES that, row by row, and aborts the whole migration if any row disagrees.
--   The default is dropped before the triggers are created: a column default would fill
--   the label before a BEFORE INSERT trigger could see a NULL, and the trigger would never
--   choose the writer's real default building.
--
-- SEARCH SIGNATURES — the same discipline as 022/023.
--   Adding a parameter changes the input signature. CREATE OR REPLACE with the new
--   signature would NOT replace the 024 function; it would create a second overload, and
--   because the new parameter has a default, a call without it would match both and fail
--   as "function is not unique". So the exact 024 signatures are DROPped first, then the
--   new ones created and GRANTed. The bodies are 024's, byte for byte, plus one line per
--   ownership predicate:
--       AND (match_buildings IS NULL OR dc.building = ANY(match_buildings))
--   The 024 security argument is unchanged: the new line only ever removes rows.
--
-- TRANSACTION: one BEGIN ... COMMIT. Either every step lands or none does — in particular
-- there is never a moment with the search functions dropped and not yet recreated.
--
-- RE-RUNNING: guarded where it is cheap (IF NOT EXISTS, DROP ... IF EXISTS, a default
-- building only for a user who has none, the threads back-fill only when the column is
-- new). A second run changes no data.

BEGIN;

-- ── 1. buildings ──
CREATE TABLE IF NOT EXISTS public.buildings (
  user_id     UUID     NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
  id          TEXT     NOT NULL,
  name        TEXT     NOT NULL,
  is_default  BOOLEAN  NOT NULL DEFAULT false,
  PRIMARY KEY (user_id, id)
);

-- At most one default building per user: the triggers below pick "the" default.
CREATE UNIQUE INDEX IF NOT EXISTS buildings_one_default_per_user
  ON public.buildings (user_id) WHERE is_default;

ALTER TABLE public.buildings ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS buildings_owner_select ON public.buildings;
CREATE POLICY buildings_owner_select ON public.buildings
  FOR SELECT TO authenticated
  USING (user_id = (SELECT auth.uid()));

-- ── 2. one default building for every user who already owns anything ──
-- The design names documents and threads; the other three labelled tables are included
-- too, because each of their rows will need (user_id, 'default') to exist for its foreign
-- key, and a user can in principle own a chunk, a table or a card without a document row.
-- A user who already has a default building (a re-run) is skipped.
INSERT INTO public.buildings (user_id, id, name, is_default)
SELECT u.user_id, 'default', 'Default', true
FROM (
  SELECT user_id FROM public.documents       WHERE user_id IS NOT NULL
  UNION
  SELECT user_id FROM public.document_chunks WHERE user_id IS NOT NULL
  UNION
  SELECT user_id FROM public.structured_data WHERE user_id IS NOT NULL
  UNION
  SELECT user_id FROM public.table_cards
  UNION
  SELECT user_id FROM public.threads
) u
WHERE NOT EXISTS (
  SELECT 1 FROM public.buildings b WHERE b.user_id = u.user_id AND b.is_default
)
ON CONFLICT (user_id, id) DO NOTHING;

-- ── 3a. the label columns, every existing row labelled 'default' (see header) ──
-- First remember whether this is the run that adds them: the back-fill check in 3c is
-- about the rows labelled NOW, and on a later re-run rows may rightly carry other
-- buildings than their user's default.
CREATE TEMP TABLE m026_state ON COMMIT DROP AS
SELECT NOT EXISTS (
  SELECT 1 FROM information_schema.columns
  WHERE table_schema = 'public' AND table_name = 'documents' AND column_name = 'building'
) AS adding_labels;

ALTER TABLE public.documents       ADD COLUMN IF NOT EXISTS building TEXT DEFAULT 'default';
ALTER TABLE public.document_chunks ADD COLUMN IF NOT EXISTS building TEXT DEFAULT 'default';
ALTER TABLE public.structured_data ADD COLUMN IF NOT EXISTS building TEXT DEFAULT 'default';
ALTER TABLE public.table_cards     ADD COLUMN IF NOT EXISTS building TEXT DEFAULT 'default';

-- ── 3b. no column default from here on: new rows are labelled by the triggers (step 6) ──
ALTER TABLE public.documents       ALTER COLUMN building DROP DEFAULT;
ALTER TABLE public.document_chunks ALTER COLUMN building DROP DEFAULT;
ALTER TABLE public.structured_data ALTER COLUMN building DROP DEFAULT;
ALTER TABLE public.table_cards     ALTER COLUMN building DROP DEFAULT;

-- ── 3c. prove the back-fill: every row carries the label the design asks for ──
--   documents / table_cards : their user's default building
--   chunks / structured_data: their document's label
-- Any disagreement aborts the transaction, so nothing of this migration lands.
DO $$
DECLARE
  bad_docs   BIGINT;
  bad_chunks BIGINT;
  bad_sd     BIGINT;
  bad_cards  BIGINT;
BEGIN
  IF NOT (SELECT adding_labels FROM m026_state) THEN
    RETURN;  -- a re-run: the labels were added and checked by the first run
  END IF;

  SELECT count(*) INTO bad_docs
  FROM public.documents d
  WHERE d.user_id IS NOT NULL
    AND d.building IS DISTINCT FROM (
      SELECT b.id FROM public.buildings b WHERE b.user_id = d.user_id AND b.is_default);

  SELECT count(*) INTO bad_chunks
  FROM public.document_chunks dc
  JOIN public.documents d ON d.id = dc.document_id
  WHERE dc.building IS DISTINCT FROM d.building;

  SELECT count(*) INTO bad_sd
  FROM public.structured_data sd
  JOIN public.documents d ON d.id = sd.document_id
  WHERE sd.building IS DISTINCT FROM d.building;

  SELECT count(*) INTO bad_cards
  FROM public.table_cards tc
  WHERE tc.building IS DISTINCT FROM (
      SELECT b.id FROM public.buildings b WHERE b.user_id = tc.user_id AND b.is_default);

  IF bad_docs + bad_chunks + bad_sd + bad_cards > 0 THEN
    RAISE EXCEPTION
      '026 back-fill check failed: % documents, % chunks, % structured_data, % table_cards carry the wrong building',
      bad_docs, bad_chunks, bad_sd, bad_cards;
  END IF;
END;
$$;

-- ── 4. NOT NULL ──
ALTER TABLE public.documents       ALTER COLUMN building SET NOT NULL;
ALTER TABLE public.document_chunks ALTER COLUMN building SET NOT NULL;
ALTER TABLE public.structured_data ALTER COLUMN building SET NOT NULL;
ALTER TABLE public.table_cards     ALTER COLUMN building SET NOT NULL;

-- ── 5. foreign keys (MATCH SIMPLE: a NULL user_id skips the check), plus the index each
--       needs so a building rename (ON UPDATE CASCADE) and a building filter do not scan ──
ALTER TABLE public.documents       DROP CONSTRAINT IF EXISTS documents_building_fkey;
ALTER TABLE public.documents       ADD CONSTRAINT documents_building_fkey
  FOREIGN KEY (user_id, building) REFERENCES public.buildings (user_id, id) ON UPDATE CASCADE;

ALTER TABLE public.document_chunks DROP CONSTRAINT IF EXISTS document_chunks_building_fkey;
ALTER TABLE public.document_chunks ADD CONSTRAINT document_chunks_building_fkey
  FOREIGN KEY (user_id, building) REFERENCES public.buildings (user_id, id) ON UPDATE CASCADE;

ALTER TABLE public.structured_data DROP CONSTRAINT IF EXISTS structured_data_building_fkey;
ALTER TABLE public.structured_data ADD CONSTRAINT structured_data_building_fkey
  FOREIGN KEY (user_id, building) REFERENCES public.buildings (user_id, id) ON UPDATE CASCADE;

ALTER TABLE public.table_cards     DROP CONSTRAINT IF EXISTS table_cards_building_fkey;
ALTER TABLE public.table_cards     ADD CONSTRAINT table_cards_building_fkey
  FOREIGN KEY (user_id, building) REFERENCES public.buildings (user_id, id) ON UPDATE CASCADE;

CREATE INDEX IF NOT EXISTS documents_user_building_idx       ON public.documents       (user_id, building);
CREATE INDEX IF NOT EXISTS document_chunks_user_building_idx ON public.document_chunks (user_id, building);
CREATE INDEX IF NOT EXISTS structured_data_user_building_idx ON public.structured_data (user_id, building);
CREATE INDEX IF NOT EXISTS table_cards_user_building_idx     ON public.table_cards     (user_id, building);

-- ── 6. triggers: fill a NULL label on insert ──
-- SECURITY DEFINER (with a pinned search_path, as handle_new_user in 005 and is_admin in
-- 015) because an authenticated writer has no INSERT policy on buildings and cannot read
-- another table's rows under RLS. That is safe here: the functions only fill a label the
-- writer left empty, and the row's own RLS WITH CHECK still runs after the trigger — if it
-- rejects the row, the whole statement rolls back, including any building created below.

-- The user's default building id; creates ('default', 'Default', true) when they have none.
CREATE OR REPLACE FUNCTION public.default_building_for(p_user_id UUID)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
  v_id TEXT;
BEGIN
  SELECT id INTO v_id FROM public.buildings WHERE user_id = p_user_id AND is_default;
  IF v_id IS NULL THEN
    INSERT INTO public.buildings (user_id, id, name, is_default)
    VALUES (p_user_id, 'default', 'Default', true)
    ON CONFLICT (user_id, id) DO NOTHING;
    v_id := 'default';
  END IF;
  RETURN v_id;
END;
$$;

REVOKE EXECUTE ON FUNCTION public.default_building_for(UUID) FROM PUBLIC, anon, authenticated;

CREATE OR REPLACE FUNCTION public.documents_fill_building()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
BEGIN
  IF NEW.building IS NULL THEN
    IF NEW.scope = 'global' THEN
      RAISE EXCEPTION 'global document needs a building'
        USING ERRCODE = 'not_null_violation';
    END IF;
    IF NEW.user_id IS NOT NULL THEN
      NEW.building := public.default_building_for(NEW.user_id);
    END IF;
  END IF;
  RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION public.copy_building_from_document()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
BEGIN
  IF NEW.building IS NULL THEN
    SELECT d.building INTO NEW.building
    FROM public.documents d
    WHERE d.id = NEW.document_id;
  END IF;
  RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION public.table_cards_fill_building()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
BEGIN
  IF NEW.building IS NULL THEN
    SELECT sd.building INTO NEW.building
    FROM public.structured_data sd
    WHERE sd.user_id = NEW.user_id AND sd.table_name = NEW.table_name
    ORDER BY sd.created_at DESC NULLS LAST
    LIMIT 1;
    IF NEW.building IS NULL THEN
      NEW.building := public.default_building_for(NEW.user_id);
    END IF;
  END IF;
  RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS documents_fill_building ON public.documents;
CREATE TRIGGER documents_fill_building
  BEFORE INSERT ON public.documents
  FOR EACH ROW EXECUTE FUNCTION public.documents_fill_building();

DROP TRIGGER IF EXISTS document_chunks_fill_building ON public.document_chunks;
CREATE TRIGGER document_chunks_fill_building
  BEFORE INSERT ON public.document_chunks
  FOR EACH ROW EXECUTE FUNCTION public.copy_building_from_document();

DROP TRIGGER IF EXISTS structured_data_fill_building ON public.structured_data;
CREATE TRIGGER structured_data_fill_building
  BEFORE INSERT ON public.structured_data
  FOR EACH ROW EXECUTE FUNCTION public.copy_building_from_document();

DROP TRIGGER IF EXISTS table_cards_fill_building ON public.table_cards;
CREATE TRIGGER table_cards_fill_building
  BEFORE INSERT ON public.table_cards
  FOR EACH ROW EXECUTE FUNCTION public.table_cards_fill_building();

-- ── 7. threads.buildings, existing threads back-filled to '{default}' ──
-- Guarded so the back-fill runs only when the column is new: on a re-run it would
-- otherwise overwrite chats that have since been given a real set (or an empty one).
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = 'public' AND table_name = 'threads' AND column_name = 'buildings'
  ) THEN
    ALTER TABLE public.threads ADD COLUMN buildings TEXT[] NOT NULL DEFAULT '{}';
    UPDATE public.threads SET buildings = '{default}';
  END IF;
END;
$$;

-- ── 8. the two search RPCs: drop the exact 024 signatures, recreate with match_buildings ──
DROP FUNCTION IF EXISTS match_document_chunks_hybrid(vector(1536), TEXT, UUID, INT, JSONB, INT, TEXT, TEXT);
DROP FUNCTION IF EXISTS match_document_chunks_with_filters(vector(1536), UUID, INT, JSONB, TEXT, TEXT);

-- 8a. match_document_chunks_with_filters — 024's body, plus the building line.
CREATE OR REPLACE FUNCTION match_document_chunks_with_filters(
  query_embedding   vector(1536),
  match_user_id     UUID,
  match_count       INT     DEFAULT 5,
  metadata_filter   JSONB   DEFAULT NULL,
  match_folder_path TEXT    DEFAULT NULL,
  match_scope       TEXT    DEFAULT NULL,
  match_buildings   TEXT[]  DEFAULT NULL
)
RETURNS TABLE (
  id UUID, document_id UUID, content TEXT, similarity FLOAT,
  file_name TEXT, folder_path TEXT, doc_title TEXT,
  page_start INT, page_end INT, section_path TEXT, tags TEXT[]
)
LANGUAGE plpgsql
SECURITY INVOKER
AS $$
BEGIN
  RETURN QUERY
  SELECT dc.id, dc.document_id, dc.content,
         1 - (dc.embedding <=> query_embedding) AS similarity,
         dc.file_name, dc.folder_path, dc.doc_title,
         dc.page_start, dc.page_end, dc.section_path, dc.tags
  FROM document_chunks dc
  JOIN public.documents d ON dc.document_id = d.id
  WHERE (dc.user_id = match_user_id OR d.scope = 'global')
    AND dc.embedding IS NOT NULL
    AND (metadata_filter IS NULL OR d.metadata @> metadata_filter)
    AND (match_folder_path IS NULL
         OR d.folder_path = match_folder_path
         OR d.folder_path LIKE match_folder_path
            || (CASE WHEN match_folder_path = '/' THEN '%' ELSE '/%' END))
    AND (match_scope IS NULL OR d.scope = match_scope)
    AND (match_buildings IS NULL OR dc.building = ANY(match_buildings))
  ORDER BY dc.embedding <=> query_embedding
  LIMIT match_count;
END;
$$;

GRANT EXECUTE ON FUNCTION match_document_chunks_with_filters(vector(1536), UUID, INT, JSONB, TEXT, TEXT, TEXT[]) TO authenticated;

-- 8b. match_document_chunks_hybrid — 024's body, plus the building line in BOTH legs.
CREATE OR REPLACE FUNCTION match_document_chunks_hybrid(
  query_embedding    vector(1536),
  query_text         TEXT,
  match_user_id      UUID,
  match_count        INT     DEFAULT 20,
  metadata_filter    JSONB   DEFAULT NULL,
  rrf_k              INT     DEFAULT 60,
  match_folder_path TEXT     DEFAULT NULL,
  match_scope       TEXT     DEFAULT NULL,
  match_buildings   TEXT[]   DEFAULT NULL
)
RETURNS TABLE (
  id UUID, document_id UUID, content TEXT, rrf_score FLOAT,
  file_name TEXT, folder_path TEXT, doc_title TEXT,
  page_start INT, page_end INT, section_path TEXT, tags TEXT[]
)
LANGUAGE plpgsql
SECURITY INVOKER
AS $$
BEGIN
  RETURN QUERY
  WITH vector_results AS (
    SELECT dc.id, dc.document_id, dc.content,
           dc.file_name, dc.folder_path, dc.doc_title,
           dc.page_start, dc.page_end, dc.section_path, dc.tags,
           ROW_NUMBER() OVER (ORDER BY dc.embedding <=> query_embedding) AS vector_rank
    FROM document_chunks dc
    JOIN public.documents d ON dc.document_id = d.id
    WHERE (dc.user_id = match_user_id OR d.scope = 'global')
      AND dc.embedding IS NOT NULL
      AND (metadata_filter IS NULL OR d.metadata @> metadata_filter)
      AND (match_folder_path IS NULL
           OR d.folder_path = match_folder_path
           OR d.folder_path LIKE match_folder_path
              || (CASE WHEN match_folder_path = '/' THEN '%' ELSE '/%' END))
      AND (match_scope IS NULL OR d.scope = match_scope)
      AND (match_buildings IS NULL OR dc.building = ANY(match_buildings))
    ORDER BY dc.embedding <=> query_embedding
    LIMIT match_count * 2
  ),
  keyword_results AS (
    SELECT dc.id, dc.document_id, dc.content,
           dc.file_name, dc.folder_path, dc.doc_title,
           dc.page_start, dc.page_end, dc.section_path, dc.tags,
           ROW_NUMBER() OVER (ORDER BY ts_rank_cd(dc.tsv, websearch_to_tsquery('english', query_text)) DESC) AS keyword_rank
    FROM document_chunks dc
    JOIN public.documents d ON dc.document_id = d.id
    WHERE (dc.user_id = match_user_id OR d.scope = 'global')
      AND dc.tsv IS NOT NULL
      AND dc.tsv @@ websearch_to_tsquery('english', query_text)
      AND (metadata_filter IS NULL OR d.metadata @> metadata_filter)
      AND (match_folder_path IS NULL
           OR d.folder_path = match_folder_path
           OR d.folder_path LIKE match_folder_path
              || (CASE WHEN match_folder_path = '/' THEN '%' ELSE '/%' END))
      AND (match_scope IS NULL OR d.scope = match_scope)
      AND (match_buildings IS NULL OR dc.building = ANY(match_buildings))
    ORDER BY ts_rank_cd(dc.tsv, websearch_to_tsquery('english', query_text)) DESC
    LIMIT match_count * 2
  ),
  combined AS (
    SELECT
      COALESCE(v.id, k.id) AS id,
      COALESCE(v.document_id, k.document_id) AS document_id,
      COALESCE(v.content, k.content) AS content,
      COALESCE(v.file_name, k.file_name) AS file_name,
      COALESCE(v.folder_path, k.folder_path) AS folder_path,
      COALESCE(v.doc_title, k.doc_title) AS doc_title,
      COALESCE(v.page_start, k.page_start) AS page_start,
      COALESCE(v.page_end, k.page_end) AS page_end,
      COALESCE(v.section_path, k.section_path) AS section_path,
      COALESCE(v.tags, k.tags) AS tags,
      (COALESCE(1.0 / (rrf_k + v.vector_rank), 0)
       + COALESCE(1.0 / (rrf_k + k.keyword_rank), 0))::FLOAT AS rrf_score
    FROM vector_results v
    FULL OUTER JOIN keyword_results k ON v.id = k.id
  )
  SELECT combined.id, combined.document_id, combined.content, combined.rrf_score,
         combined.file_name, combined.folder_path, combined.doc_title,
         combined.page_start, combined.page_end, combined.section_path, combined.tags
  FROM combined
  ORDER BY combined.rrf_score DESC
  LIMIT match_count;
END;
$$;

GRANT EXECUTE ON FUNCTION match_document_chunks_hybrid(vector(1536), TEXT, UUID, INT, JSONB, INT, TEXT, TEXT, TEXT[]) TO authenticated;

COMMIT;
