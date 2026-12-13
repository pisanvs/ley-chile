import { describe, it, expect, vi, beforeEach } from 'vitest'

/** `nombres_uso_comun` (added by #35) can lag its own migration in production,
 *  exactly like `observaciones`/`doble_articulado`/`refundido_por` already do
 *  for getAvisos/getRefundido. getNorma, getNormaById and resolveAlias select
 *  it too but had no such tolerance, so a norma table missing the column 500s
 *  every /norma, /ley, /guia and /cambios page that resolves a norma by key. */

const query = vi.fn()
vi.mock('./db', () => ({ pool: { query } }))

const MISSING_COLUMN = Object.assign(new Error('column "nombres_uso_comun" does not exist'), {
  code: '42703',
})

const ROW = {
  id_norma: 20330, tipo: 'ley', numero: '20330', titulo: 'T', organismo: 'M',
  derogado: false, fecha_publicacion: '2009-02-25', law_dir: 'leyes/20330',
}

beforeEach(() => {
  vi.resetModules()
  query.mockReset()
})

describe('getNorma degrades when nombres_uso_comun is missing', () => {
  it('retries without the column and still returns the norma', async () => {
    query
      .mockRejectedValueOnce(MISSING_COLUMN)
      .mockResolvedValueOnce({ rows: [ROW] })
    const { getNorma } = await import('./norma')
    const norma = await getNorma('ley', '20330')
    expect(norma).toMatchObject({ idNorma: 20330, tipo: 'ley', numero: '20330' })
    expect(norma!.nombresUsoComun).toEqual([])
  })

  it('still throws any other error', async () => {
    query.mockRejectedValueOnce(new Error('connection refused'))
    const { getNorma } = await import('./norma')
    await expect(getNorma('ley', '20330')).rejects.toThrow('connection refused')
  })
})

describe('getNormaById degrades when nombres_uso_comun is missing', () => {
  it('retries without the column and still returns the norma', async () => {
    query
      .mockRejectedValueOnce(MISSING_COLUMN)
      .mockResolvedValueOnce({ rows: [ROW] })
    const { getNormaById } = await import('./norma')
    const norma = await getNormaById(20330)
    expect(norma).toMatchObject({ idNorma: 20330 })
  })
})

describe('resolveAlias degrades when nombres_uso_comun is missing', () => {
  it('retries without the column and still resolves an unambiguous numero', async () => {
    query
      .mockRejectedValueOnce(MISSING_COLUMN)
      .mockResolvedValueOnce({ rows: [ROW] })
    const { resolveAlias } = await import('./norma')
    const norma = await resolveAlias('20330')
    expect(norma).toMatchObject({ idNorma: 20330 })
  })
})
