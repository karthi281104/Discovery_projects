import { describe, it, expect, vi, beforeEach } from 'vitest'
import {
  adminLogin,
  adminLogout,
  clearAdminAuthState,
  createAdminEvent,
  deleteAdminEvent,
  getCategories,
} from '../api'

describe('API client, HttpOnly cookie credentials, and CSRF header reliability', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    localStorage.clear()
    clearAdminAuthState()
    document.cookie = 'csrf_token=; Max-Age=0; path=/'
  })

  it('uses cookie credentials and X-CSRF-Token without persisting tokens in localStorage', async () => {
    const loginMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({
        access_token: 'cookie-issued',
        token_type: 'bearer',
        csrf_token: 'csrf-secret-123',
      }),
    })
    globalThis.fetch = loginMock

    await adminLogin('admin@example.com', 'supersecret')
    expect(localStorage.getItem('admin_token')).toBeNull()

    const mockFetch = vi.fn().mockResolvedValue({
      ok: true,
      status: 201,
      json: async () => ({ id: 10, title: 'Created Event' }),
    })
    globalThis.fetch = mockFetch

    await createAdminEvent({
      title: 'Created Event',
      description: 'Event description',
      organizer_name: 'Organizer',
      event_type: 'conference',
      mode: 'offline',
      start_date: '2026-11-20T10:00:00Z',
      registration_url: 'https://example.com/reg',
    })

    expect(mockFetch).toHaveBeenCalledTimes(1)
    const [url, init] = mockFetch.mock.calls[0]
    expect(url).toBe('/api/v1/admin/events')
    expect(init.method).toBe('POST')
    expect(init.credentials).toBe('include')

    // Verify headers contain BOTH Content-Type and X-CSRF-Token (no localStorage Authorization token)
    expect(init.headers).toEqual({
      'Content-Type': 'application/json',
      'X-CSRF-Token': 'csrf-secret-123',
    })
  })

  it('clears CSRF state on logout', async () => {
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ access_token: 'tok', token_type: 'bearer', csrf_token: 'csrf-abc' }),
    })
    await adminLogin('admin@example.com', 'secret')

    const logoutMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ status: 'logged_out' }),
    })
    globalThis.fetch = logoutMock
    await adminLogout()

    expect(logoutMock).toHaveBeenCalledWith(
      '/api/v1/admin/logout',
      expect.objectContaining({
        method: 'POST',
        credentials: 'include',
        headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-abc' }),
      })
    )
  })

  it('preserves Content-Type on public requests without CSRF header', async () => {
    const mockFetch = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => [{ id: 1, name: 'Tech', slug: 'tech' }],
    })
    globalThis.fetch = mockFetch

    const result = await getCategories()
    expect(result).toHaveLength(1)

    const [, init] = mockFetch.mock.calls[0]
    expect(init.credentials).toBe('include')
    expect(init.headers['Content-Type']).toBe('application/json')
    expect(init.headers.Authorization).toBeUndefined()
    expect(init.headers['X-CSRF-Token']).toBeUndefined()
  })

  it('handles 204 No Content responses cleanly as null', async () => {
    const mockFetch = vi.fn().mockResolvedValue({
      ok: true,
      status: 204,
      json: async () => {
        throw new Error('Should not call json on 204')
      },
    })
    globalThis.fetch = mockFetch

    const result = await deleteAdminEvent(99)
    expect(result).toBeNull()
  })

  it('extracts error detail string properly from API error response', async () => {
    const mockFetch = vi.fn().mockResolvedValue({
      ok: false,
      status: 400,
      json: async () => ({ detail: 'Custom validation error message' }),
    })
    globalThis.fetch = mockFetch

    await expect(adminLogin('bad@example.com', 'pwd')).rejects.toThrow(
      'Custom validation error message (400)'
    )
  })

  it('falls back to default message if error response is not JSON', async () => {
    const mockFetch = vi.fn().mockResolvedValue({
      ok: false,
      status: 502,
      json: async () => {
        throw new Error('Bad gateway HTML')
      },
    })
    globalThis.fetch = mockFetch

    await expect(getCategories()).rejects.toThrow('Request failed (502)')
  })
})
