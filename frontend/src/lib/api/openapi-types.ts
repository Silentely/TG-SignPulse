/**
 * FastAPI OpenAPI 契约类型提取辅助：
 * 直接从 `openapi.generated.d.ts` 派生后端 Pydantic Schema 与接口响应类型，
 * 避免前后端 DTO 手工维护导致的字段漂移。
 */
import type { components, paths } from './openapi.generated'

/** 提取后端 Pydantic Schema 类型，例如 ApiSchema<'GlobalSettings'> */
export type ApiSchema<Name extends keyof components['schemas']> = components['schemas'][Name]

/** 提取指定 OpenAPI 路径与 HTTP 方法的 200 JSON 响应类型 */
export type ApiJsonResponse<
  P extends keyof paths,
  M extends keyof paths[P],
> = paths[P][M] extends { responses: { 200: { content: { 'application/json': infer R } } } }
  ? R
  : never

/** 常用后端契约导出（供前端 API 层逐步对齐） */
export type OpenApiPaths = paths
export type OpenApiSchemas = components['schemas']
