'use client'

import { FormEvent, useCallback, useEffect, useState } from 'react'
import toast from 'react-hot-toast'
import AppShell from '@/components/layout/AppShell'
import apiClient from '@/lib/api-client'
import { supabase } from '@/lib/supabase'

interface Session {
  id: string; source: string; external_id?: string; visitor_name?: string
  visitor_email?: string; status: string; last_message_at?: string
}
interface Message { id: string; role: string; content: string; created_at: string }
interface DmStatus {
  verify_token_set: boolean; access_token_set: boolean; account_id_set: boolean
  dm_auto_reply_enabled: boolean; tables: Record<string, string>
  last_inbound_at: string | null; instagram_session_count: number
}

const SOURCE_LABELS: Record<string, string> = { website: 'Web sitesi', instagram: 'Instagram', youtube: 'YouTube' }
const STATUS_LABELS: Record<string, string> = { active: 'Bot yanıtlıyor', manual: 'Manuel', closed: 'Kapalı', converted: 'Müşteri oldu' }

function errorDetail(err: unknown, fallback: string): string {
  const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
  return typeof detail === 'string' ? detail : fallback
}

function sessionName(s: Session): string {
  if (s.visitor_name) return s.visitor_name
  if (s.source === 'instagram') return `Instagram · ${s.external_id ? s.external_id.slice(-6) : 'kullanıcı'}`
  return 'Anonim ziyaretçi'
}

/** Instagram mesajı hiç görünmüyorsa nedenini söyler. */
function statusProblems(status: DmStatus): string[] {
  const problems: string[] = []
  const missing = Object.entries(status.tables).filter(([, v]) => v !== 'ok').map(([k]) => k)
  if (missing.length) problems.push(`Veritabanında eksik ya da erişilemeyen tablo: ${missing.join(', ')}. 017 ve 021 numaralı güncellemeler uygulanmalı.`)
  if (!status.verify_token_set) problems.push('META_VERIFY_TOKEN sunucuda tanımlı değil — Meta, mesaj bildirim adresini doğrulayamaz.')
  if (!status.access_token_set || !status.account_id_set) problems.push('Instagram erişim tokenı ya da hesap kimliği sunucuda tanımlı değil.')
  if (!problems.length && !status.last_inbound_at) problems.push('Sunucuya Instagram’dan henüz hiç mesaj ulaşmamış. Meta Developers’da Webhooks → Instagram → “messages” aboneliği açık olmalı ve uygulama Canlı modda (instagram_manage_messages izni onaylı) olmalı.')
  if (!status.dm_auto_reply_enabled) problems.push('Otomatik Instagram yanıtı kapalı (INSTAGRAM_DM_ENABLED). Gelen mesajlar yine de burada görünür; panelden yanıt gönderilemez.')
  return problems
}

export default function MessagesPage() {
  const [sessions, setSessions] = useState<Session[]>([])
  const [selected, setSelected] = useState<Session | null>(null)
  const [messages, setMessages] = useState<Message[]>([])
  const [draft, setDraft] = useState('')
  const [loadError, setLoadError] = useState<string | null>(null)
  const [status, setStatus] = useState<DmStatus | null>(null)

  const loadSessions = useCallback(async () => {
    try {
      const { data } = await apiClient.get('/messages/sessions')
      setSessions(data)
      setLoadError(null)
    } catch (err) {
      setLoadError(errorDetail(err, 'Mesajlar yüklenemedi. Veritabanı güncellemesi (017) uygulanmamış olabilir.'))
    }
  }, [])
  const loadMessages = useCallback(async (id: string) => {
    try {
      const { data } = await apiClient.get(`/messages/sessions/${id}`)
      setMessages(data)
    } catch { /* liste hatası zaten gösteriliyor */ }
  }, [])

  useEffect(() => {
    loadSessions()
    apiClient.get('/meta/status').then(({ data }) => setStatus(data)).catch(() => {})
  }, [loadSessions])

  useEffect(() => { if (selected) loadMessages(selected.id) }, [selected, loadMessages])

  // Canlı güncelleme (Supabase Realtime) + yedek olarak 15 sn'de bir yenileme:
  // Realtime yayını açık değilse de yeni mesajlar sayfa yenilemeden görünür.
  useEffect(() => {
    const channel = supabase.channel('chat_messages')
      .on('postgres_changes', { event: 'INSERT', schema: 'public', table: 'chat_messages' }, () => {
        loadSessions()
        if (selected) loadMessages(selected.id)
      })
      .subscribe()
    const timer = setInterval(() => {
      loadSessions()
      if (selected) loadMessages(selected.id)
    }, 15000)
    return () => { supabase.removeChannel(channel); clearInterval(timer) }
  }, [selected, loadSessions, loadMessages])

  const reply = async (e: FormEvent) => {
    e.preventDefault()
    if (!selected || !draft.trim()) return
    try {
      await apiClient.post(`/messages/sessions/${selected.id}/reply`, { content: draft })
      setDraft('')
      await loadMessages(selected.id)
    } catch (err) { toast.error(errorDetail(err, 'Yanıt gönderilemedi')) }
  }

  const toggleMode = async () => {
    if (!selected) return
    try {
      const { data } = await apiClient.post(`/messages/sessions/${selected.id}/mode`, { manual: selected.status !== 'manual' })
      setSelected(data)
      loadSessions()
    } catch (err) { toast.error(errorDetail(err, 'Mod değiştirilemedi')) }
  }

  const problems = status ? statusProblems(status) : []

  return <AppShell>
    {(loadError || problems.length > 0) && (
      <div style={{ background: '#fffbeb', border: '1px solid #fcd34d', borderRadius: 12, padding: '12px 16px', marginBottom: 12, color: '#92400e', fontSize: 13 }}>
        {loadError && <p style={{ margin: 0, fontWeight: 600 }}>{loadError}</p>}
        {problems.map(p => <p key={p} style={{ margin: loadError ? '6px 0 0' : 0 }}>{p}</p>)}
        {status?.last_inbound_at && <p style={{ margin: '6px 0 0' }}>Son gelen Instagram mesajı: {new Date(status.last_inbound_at).toLocaleString('tr-TR')}</p>}
      </div>
    )}
    <div style={{ height: 'calc(100vh - 170px)', minHeight: 420, display: 'grid', gridTemplateColumns: 'minmax(220px, 330px) 1fr', background: '#fff', border: '1px solid #e2e8f0', borderRadius: 14, overflow: 'hidden' }}>
      <aside style={{ borderRight: '1px solid #e2e8f0', overflowY: 'auto' }}>
        {!sessions.length && !loadError && <p style={{ padding: 16, color: '#94a3b8', fontSize: 13 }}>Henüz mesaj yok.</p>}
        {sessions.map(s => (
          <button key={s.id} onClick={() => setSelected(s)} style={{ width: '100%', textAlign: 'left', border: 0, borderBottom: '1px solid #f1f5f9', background: selected?.id === s.id ? '#eff6ff' : '#fff', padding: 16, cursor: 'pointer' }}>
            <strong style={{ color: '#0f172a' }}>{sessionName(s)}</strong>
            <div style={{ fontSize: 12, color: '#64748b' }}>{SOURCE_LABELS[s.source] || s.source} · {STATUS_LABELS[s.status] || s.status}</div>
            <time style={{ fontSize: 11, color: '#94a3b8' }}>{s.last_message_at ? new Date(s.last_message_at).toLocaleString('tr-TR') : ''}</time>
          </button>
        ))}
      </aside>
      <section style={{ display: 'flex', flexDirection: 'column', minWidth: 0 }}>
        {selected ? <>
          <header style={{ padding: 16, borderBottom: '1px solid #e2e8f0', display: 'flex', justifyContent: 'space-between', gap: 12, color: '#0f172a' }}>
            <span><strong>{sessionName(selected)}</strong> · {SOURCE_LABELS[selected.source] || selected.source}</span>
            <button onClick={toggleMode}>{selected.status === 'manual' ? 'Bota devret' : 'Manuel moda al'}</button>
          </header>
          <div style={{ flex: 1, overflowY: 'auto', padding: 20, display: 'flex', flexDirection: 'column', gap: 10 }}>
            {messages.map(m => (
              <div key={m.id} style={{ alignSelf: m.role === 'user' ? 'flex-start' : 'flex-end', maxWidth: '75%', background: m.role === 'user' ? '#f4f6fa' : '#1b458c', color: m.role === 'user' ? '#1b2a41' : '#fff', padding: '10px 13px', borderRadius: 12, whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>
                {m.content}
                <div style={{ fontSize: 10, opacity: 0.7, marginTop: 4 }}>{new Date(m.created_at).toLocaleString('tr-TR')}</div>
              </div>
            ))}
          </div>
          <form onSubmit={reply} style={{ display: 'flex', gap: 8, padding: 14, borderTop: '1px solid #e2e8f0' }}>
            <input value={draft} onChange={e => setDraft(e.target.value)} style={{ flex: 1, padding: 10, color: '#0f172a', border: '1px solid #cbd5e1', borderRadius: 8 }} placeholder="Manuel yanıt…" />
            <button>Gönder</button>
          </form>
        </> : <div style={{ margin: 'auto', color: '#94a3b8' }}>Bir oturum seçin.</div>}
      </section>
    </div>
  </AppShell>
}
