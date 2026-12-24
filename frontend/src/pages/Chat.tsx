import { useState, useEffect, useCallback, useRef } from 'react'
import { useAuth } from '@/contexts/AuthContext'
import { toast } from 'sonner'
import ThreadSidebar from '@/components/ThreadSidebar'
import MessageList from '@/components/MessageList'
import MessageInput from '@/components/MessageInput'
import FileExplorerPanel from '@/components/FileExplorerPanel'
import MetadataFilterBar from '@/components/MetadataFilterBar'
import BuildingPicker from '@/components/BuildingPicker'
import {
  getThreads,
  createThread,
  setThreadBuildings,
  getBuildings,
  deleteThread,
  getMessages,
  sendMessage,
  getUploadedFiles,
  uploadFile,
  deleteFile,
  getSettings,
  type Thread,
  type Building,
  type Message,
  type UploadedFile,
  type MetadataFieldDefinition,
  type ToolUsedEntry,
  type ToolCallEntry,
} from '@/lib/api'
import type { ToolStep } from '@/components/ToolActivity'

// The last building choice, kept in this browser so a new chat starts from it.
const LAST_BUILDINGS_KEY = 'lastBuildings'

function readLastBuildings(): string[] {
  try {
    const parsed = JSON.parse(window.localStorage.getItem(LAST_BUILDINGS_KEY) ?? '[]')
    return Array.isArray(parsed) ? parsed.filter((x): x is string => typeof x === 'string') : []
  } catch {
    return []
  }
}

function saveLastBuildings(ids: string[]) {
  try {
    window.localStorage.setItem(LAST_BUILDINGS_KEY, JSON.stringify(ids))
  } catch {
    // localStorage disabled - the choice just is not remembered
  }
}

// What a new chat starts with: the only building if there is just one, else the last choice
// with any id that no longer exists dropped.
function startingBuildings(all: Building[]): string[] {
  if (all.length === 1) return [all[0].id]
  const last = readLastBuildings()
  return all.filter((b) => last.includes(b.id)).map((b) => b.id)
}

export default function Chat() {
  const { signOut } = useAuth()
  const [threads, setThreads] = useState<Thread[]>([])
  const [activeThreadId, setActiveThreadId] = useState<string | null>(null)
  const [messages, setMessages] = useState<Message[]>([])
  const [streamingContent, setStreamingContent] = useState('')
  const [isStreaming, setIsStreaming] = useState(false)
  const [loadingThreads, setLoadingThreads] = useState(true)
  const [files, setFiles] = useState<UploadedFile[]>([])
  const [buildings, setBuildings] = useState<Building[]>([])
  const [buildingsLoaded, setBuildingsLoaded] = useState(false)
  // The tick boxes of a chat that does not exist yet. Once a thread is open, its own
  // `buildings` are shown instead, so switching threads can never carry a selection over.
  const [draftBuildings, setDraftBuildings] = useState<string[]>([])
  // Which thread `messages` belongs to: until it matches the open thread the boxes stay locked.
  const [messagesThreadId, setMessagesThreadId] = useState<string | null>(null)
  // Note: only the setter is consumed today; underscore-prefixed to satisfy
  // noUnusedLocals (pre-existing issue surfaced by the full build).
  const [_isUploading, setIsUploading] = useState(false)
  const [metadataSchema, setMetadataSchema] = useState<MetadataFieldDefinition[] | null>(null)
  const [metadataFilters, setMetadataFilters] = useState<Record<string, any>>({})
  const [filtersVisible, setFiltersVisible] = useState(false)
  // Phase 6 / Plan 06-07 — single typed state slot replaces the Phase 5
  // minimum-viable shape (flat sub-agent fields + boolean discriminator on
  // toolSteps). Structural separation via own state slot replaces the boolean.
  const [liveSubAgentTrace, setLiveSubAgentTrace] = useState<ToolUsedEntry | null>(null)
  const [toolSteps, setToolSteps] = useState<ToolStep[]>([])
  const [isToolThinking, setIsToolThinking] = useState(false)
  const abortControllerRef = useRef<AbortController | null>(null)
  // WR-09 (Phase 6 review): track the deferred file-reload timeout so it can
  // be cancelled on unmount. Without this, rapid status updates spawned many
  // outstanding setTimeouts; users navigating away while uploads were
  // processing leaked network requests after the component unmounted.
  const reloadTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const activeThreadIdRef = useRef<string | null>(null)
  const buildingsRequestRef = useRef(0)
  // Building PATCHes still in flight, and whether the first message's chat is being created:
  // while either is true, Send and the tick boxes wait, so a question can never leave with a
  // building set the server has not stored yet.
  const [buildingsSaving, setBuildingsSaving] = useState(0)
  const [creatingThread, setCreatingThread] = useState(false)
  // The chat the answer on its way belongs to. The sidebar stays clickable meanwhile, so another
  // chat (perhaps of another building) can be open: it must not show this answer.
  const [streamingThreadId, setStreamingThreadId] = useState<string | null>(null)

  const loadFiles = useCallback(async () => {
    try {
      const data = await getUploadedFiles()
      setFiles(data)
    } catch {
      // Silently fail — files panel is supplementary
    }
  }, [])

  const loadSettings = useCallback(async () => {
    try {
      const settings = await getSettings()
      setMetadataSchema(settings.metadata_schema || null)
    } catch {
      // Silently fail
    }
  }, [])

  const loadBuildings = useCallback(async () => {
    try {
      const data = await getBuildings()
      setBuildings(data)
      setDraftBuildings(startingBuildings(data))
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to load buildings')
    } finally {
      setBuildingsLoaded(true)
    }
  }, [])

  const handleUploadFile = async (
    file: File,
    folder_path: string = '/',
    scope: 'user' | 'global' = 'user',
    building: string,
  ): Promise<UploadedFile | null> => {
    setIsUploading(true)
    try {
      const uploaded = await uploadFile(file, folder_path, scope, building)

      if (uploaded.action === 'skipped') {
        toast.info('File already uploaded with identical content — skipped')
      } else if (uploaded.action === 'updated') {
        toast.success('File content changed — re-ingesting updated content')
        setFiles((prev) => prev.map((f) => f.id === uploaded.id ? uploaded : f))
      } else {
        setFiles((prev) => [uploaded, ...prev])
      }
      return uploaded
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to upload file')
      return null
    } finally {
      setIsUploading(false)
    }
  }

  const handleDeleteFile = async (fileId: string) => {
    try {
      await deleteFile(fileId)
      setFiles((prev) => prev.filter((f) => f.id !== fileId))
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to delete file')
    }
  }

  // Phase 6 / Plan 06-08 LOCKED signature (checker WARNING #3): fourth optional contentMarkdownStatus
  // propagates content_markdown_status from FileExplorerPanel polling into the row.
  const handleStatusUpdate = useCallback((
    documentId: string,
    status: string,
    errorMessage?: string,
    contentMarkdownStatus?: string,
  ) => {
    setFiles((prev) =>
      prev.map((f) => {
        if (f.id !== documentId) return f
        return {
          ...f,
          status: status as UploadedFile['status'],
          error_message: errorMessage ?? f.error_message,
          // Only overwrite content_markdown_status if the polling callback supplied a non-null value
          content_markdown_status:
            contentMarkdownStatus !== undefined
              ? (contentMarkdownStatus as UploadedFile['content_markdown_status'])
              : f.content_markdown_status,
        }
      })
    )
    // Reload files when a document becomes ready to get its metadata.
    // WR-09: cancel any pending reload before scheduling a new one so rapid
    // status flips collapse to a single trailing reload, and store the handle
    // so the unmount effect below can clear it.
    if (status === 'ready') {
      if (reloadTimeoutRef.current) clearTimeout(reloadTimeoutRef.current)
      reloadTimeoutRef.current = setTimeout(() => {
        reloadTimeoutRef.current = null
        getUploadedFiles().then(setFiles).catch(() => {})
      }, 500)
    }
  }, [])

  // WR-09: unmount cleanup — cancel the deferred reload if the component
  // unmounts before the 500ms timer fires.
  useEffect(() => {
    return () => {
      if (reloadTimeoutRef.current) {
        clearTimeout(reloadTimeoutRef.current)
        reloadTimeoutRef.current = null
      }
    }
  }, [])

  const loadThreads = useCallback(async () => {
    try {
      const data = await getThreads()
      setThreads(data)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to load threads')
    } finally {
      setLoadingThreads(false)
    }
  }, [])

  useEffect(() => {
    loadThreads()
    loadFiles()
    loadSettings()
    loadBuildings()
  }, [loadThreads, loadFiles, loadSettings, loadBuildings])

  const loadMessages = useCallback(async (threadId: string) => {
    try {
      const data = await getMessages(threadId)
      // an answer for a thread that is no longer open must not replace the open one's messages
      if (activeThreadIdRef.current !== threadId) return
      setMessages(data)
      setMessagesThreadId(threadId)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to load messages')
    }
  }, [])

  useEffect(() => {
    activeThreadIdRef.current = activeThreadId
    if (activeThreadId) {
      loadMessages(activeThreadId)
    } else {
      setMessages([])
      setMessagesThreadId(null)
    }
  }, [activeThreadId, loadMessages])

  const activeThread = threads.find((t) => t.id === activeThreadId) ?? null
  // The open thread's own buildings, else the draft for the chat that is about to start.
  const selectedBuildings: string[] = activeThreadId
    ? (activeThread?.buildings ?? [])
    : draftBuildings
  // A chat's buildings are fixed by its first message. Until the open thread's messages
  // have arrived we cannot tell whether it has one, so the boxes stay locked meanwhile.
  const locked =
    messages.length > 0 || isStreaming || (activeThreadId !== null && messagesThreadId !== activeThreadId)

  const handleBuildingsChange = async (next: string[]) => {
    if (!activeThreadId) {
      setDraftBuildings(next)
      saveLastBuildings(next)
      return
    }
    // A thread with no message yet: store the choice on the thread itself.
    const threadId = activeThreadId
    const request = ++buildingsRequestRef.current
    setThreads((prev) => prev.map((t) => (t.id === threadId ? { ...t, buildings: next } : t)))
    setBuildingsSaving((n) => n + 1)
    try {
      const updated = await setThreadBuildings(threadId, next)
      if (request === buildingsRequestRef.current) {
        setThreads((prev) => prev.map((t) => (t.id === threadId ? { ...t, buildings: updated.buildings } : t)))
      }
      saveLastBuildings(updated.buildings)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to set buildings')
      if (request === buildingsRequestRef.current) {
        // show what the server holds (e.g. a 409: the chat got a message meanwhile)
        loadThreads()
        loadMessages(threadId)
      }
    } finally {
      setBuildingsSaving((n) => n - 1)
    }
  }

  const handleNewThread = async () => {
    try {
      const thread = await createThread(undefined, startingBuildings(buildings))
      setThreads((prev) => [thread, ...prev])
      setActiveThreadId(thread.id)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to create thread')
    }
  }

  const handleDeleteThread = async (id: string) => {
    try {
      await deleteThread(id)
      setThreads((prev) => prev.filter((t) => t.id !== id))
      if (activeThreadId === id) {
        setActiveThreadId(null)
        setMessages([])
        setDraftBuildings(startingBuildings(buildings))
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to delete thread')
    }
  }

  const handleSendMessage = async (content: string) => {
    let threadId = activeThreadId

    if (selectedBuildings.length === 0) {
      toast.error('tick a building')
      return
    }
    if (buildingsSaving > 0 || creatingThread) return

    // Auto-create thread if none selected
    if (!threadId) {
      setCreatingThread(true)
      try {
        const title = content.length > 40 ? content.slice(0, 40) + '...' : content
        const thread = await createThread(title, selectedBuildings)
        saveLastBuildings(selectedBuildings)
        setThreads((prev) => [thread, ...prev])
        setActiveThreadId(thread.id)
        threadId = thread.id
      } catch (err) {
        toast.error(err instanceof Error ? err.message : 'Failed to create thread')
        return
      } finally {
        setCreatingThread(false)
      }
    }

    // Optimistically add user message
    const tempUserMsg: Message = {
      id: `temp-${Date.now()}`,
      thread_id: threadId,
      role: 'user',
      content,
      created_at: new Date().toISOString(),
    }
    setMessages((prev) => [...prev, tempUserMsg])
    setStreamingThreadId(threadId)
    setIsStreaming(true)
    setStreamingContent('')
    setToolSteps([])
    setIsToolThinking(false)

    const controller = new AbortController()
    abortControllerRef.current = controller

    try {
      let fullResponse = ''
      await sendMessage(
        threadId,
        content,
        (token) => {
          fullResponse += token
          setStreamingContent(fullResponse)
        },
        () => {
          // On done: immediately add assistant message from accumulated stream
          // so it displays without waiting for DB round-trip
          const assistantMsg: Message = {
            id: `temp-assistant-${Date.now()}`,
            thread_id: threadId!,
            role: 'assistant',
            content: fullResponse,
            created_at: new Date().toISOString(),
          }
          if (activeThreadIdRef.current === threadId) {
            setMessages((prev) => [...prev, assistantMsg])
          }
          setIsStreaming(false)
          setStreamingContent('')
          setLiveSubAgentTrace(null)
          setToolSteps([])
          setIsToolThinking(false)
          abortControllerRef.current = null
          // Reload from DB in background to get server-persisted IDs
          setTimeout(() => {
            loadMessages(threadId!)
            loadThreads()
          }, 500)
        },
        controller.signal,
        Object.keys(metadataFilters).length > 0 ? metadataFilters : undefined,
        // Phase 6 / Plan 06-07 — Sub-agent SSE callbacks now mutate the typed
        // liveSubAgentTrace slot (ToolUsedEntry) instead of separate flat fields.
        // Structural separation (own state slot) replaces the Phase 5 boolean
        // discriminator on toolSteps per RESEARCH.md migration.
        (data) => {
          setLiveSubAgentTrace({
            tool: data.agent_name ?? (data.document_name ? 'analyze_document' : 'explore_knowledge_base'),
            sub_agent_id: data.sub_agent_id,
            tool_calls: [],
            document_name: data.document_name,
            question: data.question,
            sub_agent_result: '',
          })
        },
        (token) => {
          setLiveSubAgentTrace((prev) =>
            prev ? { ...prev, sub_agent_result: (prev.sub_agent_result ?? '') + token } : prev
          )
        },
        () => {
          // CR-03 (Phase 6 review): do NOT clear liveSubAgentTrace here.
          // Trailing sub_agent_tool_done events can arrive interleaved with
          // sub_agent_done (the agent-level "done" can race with the inner-most
          // tool's finalize). Clearing here would make those tool_done updates
          // no-op against prev=null and the last in-flight tool would stay
          // 'running' until the assistant message rehydrates from DB ~500ms
          // later, producing a visible flicker.
          //
          // The outer onDone callback (above, where the assistant message is
          // materialized) is the SOLE owner of the clear. Keeping the trace
          // alive across the sub-agent done window avoids the race.
          // handleStopStreaming and the catch block also clear as safety nets.
        },
        undefined, // onError
        // Tool activity callbacks — main-agent tools (toolSteps[]) stay unchanged
        () => {
          setIsToolThinking(true)
        },
        (data) => {
          setIsToolThinking(false)
          setToolSteps((prev) => [...prev, { tool: data.tool, args: data.args, status: 'running' }])
        },
        (data) => {
          setToolSteps((prev) =>
            prev.map((s) =>
              s.tool === data.tool && s.status === 'running'
                ? { ...s, status: 'done', detail: data.detail }
                : s
            )
          )
        },
        // Phase 6 / Plan 06-07 — onSubAgentToolStart: Explorer's per-turn inner
        // tool dispatch flows into liveSubAgentTrace.tool_calls (nested), NOT
        // into the flat toolSteps[] array. SubAgentSection renders them as
        // ToolCallRow under the parent agent banner during streaming.
        (data) => {
          setLiveSubAgentTrace((prev) => {
            if (!prev) return prev
            const newCall: ToolCallEntry = {
              tool: data.tool as ToolCallEntry['tool'],
              args: data.args,
              turn: data.turn,
              status: 'running',
            }
            return { ...prev, tool_calls: [...(prev.tool_calls ?? []), newCall] }
          })
        },
        // Phase 6 / Plan 06-07 — onSubAgentToolDone: flip the matching in-flight
        // nested tool call to 'done' with result_preview. Match by (tool name AND
        // status 'running' AND same turn) for disambiguation defense-in-depth.
        (data) => {
          setLiveSubAgentTrace((prev) => {
            if (!prev) return prev
            const updated = (prev.tool_calls ?? []).map((c) =>
              c.tool === data.tool && c.status === 'running' && c.turn === data.turn
                ? { ...c, result_preview: data.result_preview, status: 'done' as const }
                : c
            )
            return { ...prev, tool_calls: updated }
          })
        },
      )
    } catch (err) {
      setIsStreaming(false)
      setStreamingContent('')
      setLiveSubAgentTrace(null)
      abortControllerRef.current = null
      if ((err as Error).name === 'AbortError') return
      toast.error(err instanceof Error ? err.message : 'Failed to send message')
    }
  }

  const handleStopStreaming = () => {
    abortControllerRef.current?.abort()
    abortControllerRef.current = null
    setIsStreaming(false)
    setStreamingContent('')
    setLiveSubAgentTrace(null)
    // Reload messages to get whatever was persisted server-side
    if (activeThreadId) loadMessages(activeThreadId)
  }

  const handleSignOut = async () => {
    try {
      await signOut()
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to sign out')
    }
  }

  const streamingHere = isStreaming && streamingThreadId === activeThreadId

  const hasReadyDocs = files.some((f) => f.status === 'ready' && f.metadata)

  const blockedHint = !buildingsLoaded
    ? 'loading buildings...'
    : buildingsSaving > 0
      ? 'saving buildings...'
      : selectedBuildings.length > 0
        ? isStreaming && !streamingHere
          ? 'another chat is still being answered...'
          : undefined
        : activeThreadId && messages.length > 0
          ? 'this chat has no building - open a new chat'
          : 'tick a building'

  return (
    <div className="flex h-screen gap-2 p-2">
      <ThreadSidebar
        threads={threads}
        activeThreadId={activeThreadId}
        onSelectThread={setActiveThreadId}
        onNewThread={handleNewThread}
        onDeleteThread={handleDeleteThread}
        onSignOut={handleSignOut}
      />

      <div className="flex min-w-0 flex-1 flex-col gap-2">
        {loadingThreads ? (
          <div className="glass flex flex-1 items-center justify-center rounded-2xl text-muted-foreground">
            Loading...
          </div>
        ) : (
          <>
            <FileExplorerPanel
              files={files}
              onUpload={handleUploadFile}
              onDelete={handleDeleteFile}
              onStatusUpdate={handleStatusUpdate}
              metadataSchema={metadataSchema}
              buildings={buildings}
              selectedBuildings={selectedBuildings}
            />
            <div className="glass flex min-h-0 flex-1 flex-col overflow-hidden rounded-2xl">
              <BuildingPicker
                buildings={buildings}
                selected={selectedBuildings}
                locked={locked}
                busy={buildingsSaving > 0 || creatingThread}
                onChange={handleBuildingsChange}
              />
              {hasReadyDocs && metadataSchema && (
                <div className="border-b border-border/60">
                  <button
                    type="button"
                    onClick={() => setFiltersVisible((v) => !v)}
                    className="flex w-full items-center gap-2 px-3 py-1.5 text-xs text-muted-foreground transition-all duration-150 hover:bg-primary/5 dark:hover:bg-primary/10"
                    aria-expanded={filtersVisible}
                    title={
                      Object.keys(metadataFilters).length > 0
                        ? 'Manual filters active — override the agent\'s auto-filtering'
                        : 'Optional: pin metadata filters to override the agent\'s auto-filtering'
                    }
                  >
                    <span>{filtersVisible ? '▾' : '▸'}</span>
                    <span>Manual filters</span>
                    {Object.keys(metadataFilters).length > 0 && (
                      <span className="ml-1 rounded-full bg-primary/15 text-primary dark:bg-primary/25 dark:text-primary-foreground px-1.5 py-0.5 text-[10px] font-medium">
                        {Object.keys(metadataFilters).length} active
                      </span>
                    )}
                  </button>
                  {filtersVisible && (
                    <MetadataFilterBar
                      schema={metadataSchema}
                      documents={files}
                      filters={metadataFilters}
                      onFilterChange={setMetadataFilters}
                    />
                  )}
                </div>
              )}
              <MessageList
                messages={messages}
                streamingContent={streamingHere ? streamingContent : ''}
                isStreaming={streamingHere}
                liveSubAgentTrace={streamingHere ? liveSubAgentTrace : null}
                toolSteps={streamingHere ? toolSteps : []}
                isToolThinking={streamingHere && isToolThinking}
              />
              <MessageInput
                onSend={handleSendMessage}
                onStop={handleStopStreaming}
                disabled={isStreaming || creatingThread}
                isStreaming={streamingHere}
                blockedHint={blockedHint}
              />
            </div>
          </>
        )}
      </div>
    </div>
  )
}
