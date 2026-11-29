'use client'

import { useCallback, useEffect, useState } from 'react'
import toast from 'react-hot-toast'
import AppShell from '@/components/layout/AppShell'
import apiClient from '@/lib/api-client'

interface QueueItem {
  id: string; platform: string; content_type: string; status: string
  scheduled_at?: string; published_at?: string; attempt_count: number; last_error?: string
}

const STATUS_LABELS: Record<string, string> = {
  pending: 'Bekleyen', scheduled: 'Zamanlanmış', publishing: 'Yayınlanıyor',
  published: 'Yayınlanmış', failed: 'Hatalı', cancelled: 'İptal',
}

const PLATFORM_LABELS: Record<string, string> = {
  youtube: 'YouTube', instagram_reels: 'Instagram Reels', instagram_post: 'Instagram Gönderi',
  facebook_video: 'Facebook Video', facebook_post: 'Facebook Gönderi',
}

const ERROR_HINTS: [string, string][] = [
  ['instagram_credentials_missing', 'Instagram erişim bilgileri sunucuda tanımlı değil (INSTAGRAM_ACCESS_TOKEN / INSTAGRAM_BUSINESS_ID).'],
  ['facebook_credentials_missing', 'Facebook Sayfa bilgileri sunucuda tanımlı değil (FACEBOOK_PAGE_ID / FACEBOOK_PAGE_ACCESS_TOKEN).'],
  ['facebook_page_token_required', 'Facebook için Sayfa erişim tokenı gerekir; Instagram tokenı Sayfaya yayın yapamaz.'],
]

function explain(error: string): string {
  const hint = ERROR_HINTS.find(([code]) => error.includes(code))
  return hint ? hint[1] : error
}

const ACTIONABLE = ['pending', 'scheduled', 'failed']
const buttonStyle = { fontSize: 12, fontWeight: 600, borderRadius: 8, padding: '6px 10px', cursor: 'pointer' } as const

export default function PublishingPage() {
  const [rows, setRows] = useState<QueueItem[]>([])
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [busy, setBusy] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      const { data } = await apiClient.get('/publishing/queue')
      setRows(data)
      setLoadError(null)
    } catch {
      setLoadError('Yayın kuyruğu yüklenemedi. Veritabanı güncellemesi (016) uygulanmamış olabilir.')
    } finally { setLoading(false) }
  }, [])

  useEffect(() => {
    load()
    const timer = setInterval(load, 15000)
    return () => clearInterval(timer)
  }, [load])

  const act = async (row: QueueItem, action: 'publish-now' | 'cancel') => {
    setBusy(row.id)
    try {
      await apiClient.post(`/publishing/queue/${row.id}/${action}`)
      toast.success(action === 'cancel' ? 'Yayın iptal edildi' : 'Yayın başlatıldı — sonuç birkaç dakika içinde burada görünür')
      await load()
    } catch (err) {
      const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
      toast.error(typeof detail === 'string' ? detail : 'İşlem başarısız')
    } finally { setBusy(null) }
  }

  return <AppShell><div style={{ maxWidth: 1100, margin: '0 auto' }}>
    <h1 style={{ color: '#0B2A4A', fontSize: 28, fontWeight: 800 }}>Yayın Kuyruğu</h1>
    <p style={{ color: '#64748b' }}>
      Onaylanan içerikler 09:00, 13:00 ve 19:00 saatlerinde, aynı platformda en az 4 saat arayla yayınlanır.
      Beklemek istemezseniz “Şimdi yayınla”yı kullanın.
    </p>
    {loadError && <p style={{ color: '#b91c1c' }}>{loadError}</p>}
    {loading ? <p>Yükleniyor…</p> : <div style={{ display: 'grid', gap: 12 }}>
      {rows.map(row => <article key={row.id} style={{ background: '#fff', border: `1px solid ${row.status === 'failed' ? '#fca5a5' : '#e2e8f0'}`, borderRadius: 12, padding: 16, display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 12 }}>
        <strong style={{ flex: '1 1 200px', color: '#0f172a' }}>{PLATFORM_LABELS[row.platform] || row.platform} · {row.content_type}</strong>
        <span style={{ flex: '0 1 120px', color: '#334155' }}>{STATUS_LABELS[row.status] || row.status}</span>
        <span style={{ flex: '1 1 180px', color: '#334155' }}>
          {row.published_at ? `Yayınlandı: ${new Date(row.published_at).toLocaleString('tr-TR')}`
            : row.scheduled_at ? `Planlanan: ${new Date(row.scheduled_at).toLocaleString('tr-TR')}`
            : 'Slot bekliyor'}
        </span>
        {ACTIONABLE.includes(row.status) && <span style={{ display: 'flex', gap: 8 }}>
          <button onClick={() => act(row, 'publish-now')} disabled={busy === row.id}
            style={{ ...buttonStyle, color: '#fff', background: '#0B2A4A', border: 'none' }}>
            {row.status === 'failed' ? 'Tekrar dene' : 'Şimdi yayınla'}
          </button>
          <button onClick={() => act(row, 'cancel')} disabled={busy === row.id}
            style={{ ...buttonStyle, color: '#64748b', background: '#f1f5f9', border: '1px solid #e2e8f0' }}>
            İptal
          </button>
        </span>}
        {row.last_error && <p style={{ flex: '1 1 100%', color: '#b91c1c', margin: 0 }}>Deneme {row.attempt_count}/3: {explain(row.last_error)}</p>}
      </article>)}
      {!rows.length && !loadError && <p style={{ color: '#94a3b8' }}>Yayın kuyruğu boş.</p>}
    </div>}
  </div></AppShell>
}
