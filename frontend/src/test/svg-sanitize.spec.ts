import { describe, expect, it } from 'vitest'
import { sanitizeMermaidSvg } from '../lib/svg-sanitize'

function parseSvgDom(svg: string): Document {
  return new DOMParser().parseFromString(svg, 'text/html')
}

describe('sanitizeMermaidSvg (DOMParser allowlist)', () => {
  it('保留合法的静态 SVG 图形元素与同文档片段引用', () => {
    const input = `
      <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">
        <defs>
          <marker id="arrow"><path d="M0,0 L10,5 L0,10 z" /></marker>
        </defs>
        <style>.node rect { fill: #15151A; stroke: #2F71E3; }</style>
        <g class="node">
          <rect x="10" y="10" width="80" height="30" rx="4" />
          <text x="50" y="30"><tspan>Start</tspan></text>
          <line x1="10" y1="40" x2="90" y2="40" marker-end="url(#arrow)" />
        </g>
      </svg>
    `
    const out = sanitizeMermaidSvg(input)
    const doc = parseSvgDom(out)
    expect(doc.querySelector('svg')).not.toBeNull()
    expect(doc.querySelector('rect')).not.toBeNull()
    expect(doc.querySelector('text tspan')?.textContent).toBe('Start')
    expect(doc.querySelector('marker#arrow path')).not.toBeNull()
    expect(doc.querySelector('style')?.textContent).toContain('.node rect')
  })

  const maliciousPayloads: Array<{ name: string; svg: string }> = [
    {
      name: 'script 与混合大小写 ScRiPt',
      svg: '<svg><ScRiPt>alert(1)</ScRiPt><g>ok</g></svg>',
    },
    {
      name: 'foreignObject 与自闭合 foreignObject',
      svg: '<svg><foreignObject><div onclick="alert(1)">x</div></foreignObject><FOREIGNOBJECT/><g>ok</g></svg>',
    },
    {
      name: 'SVG animate / set / animateTransform 元素',
      svg: '<svg><animate onbegin="alert(1)" attributeName="x" /><set attributeName="onmouseover" to="alert(1)"/><animateTransform attributeName="transform" /><g>ok</g></svg>',
    },
    {
      name: 'use 外部资源与 data: URI',
      svg: '<svg><use href="https://evil.example/x.svg#a" /><use xlink:href="data:image/svg+xml;base64,PHN2Zz4=" /><g>ok</g></svg>',
    },
    {
      name: 'image 与 feImage 元素',
      svg: '<svg><image href="https://evil.example/track.png" /><feImage href="javascript:alert(1)" /><g>ok</g></svg>',
    },
    {
      name: '未加引号事件属性与换行空白变体',
      svg: '<svg\n  ONLOAD=alert(1)\n  onClick = "alert(2)"><rect width="10" height="10" /><g>ok</g></svg>',
    },
    {
      name: 'HTML 实体编码的 javascript: 与 vbscript: URI',
      svg: '<svg><g href="&#106;&#97;&#118;&#97;&#115;&#99;&#114;&#105;&#112;&#116;:alert(1)" xlink:href="vbscript:msgbox(1)">ok</g></svg>',
    },
    {
      name: '恶意 style (@import / 外部 url / expression)',
      svg: '<svg><style>@import url("https://evil.example/a.css");</style><g style="background:url(https://evil.example/x.png)">ok</g></svg>',
    },
  ]

  for (const tc of maliciousPayloads) {
    it(`拦截高风险 SVG 载荷：${tc.name}`, () => {
      const out = sanitizeMermaidSvg(tc.svg)
      const doc = parseSvgDom(out)
      const svg = doc.querySelector('svg')
      expect(svg).not.toBeNull()

      // 断言全部禁止元素均不存在
      expect(
        svg!.querySelectorAll(
          'script, foreignobject, animate, set, animatetransform, animatemotion, use, image, feimage, iframe, object, embed',
        ).length,
      ).toBe(0)

      // 断言所有元素均无 on* 属性、无危险协议 URI
      for (const el of [svg!, ...Array.from(svg!.querySelectorAll('*'))]) {
        for (const attr of Array.from(el.attributes)) {
          expect(attr.name.toLowerCase().startsWith('on')).toBe(false)
          if (['href', 'xlink:href', 'src'].includes(attr.name.toLowerCase())) {
            expect(attr.value).toMatch(/^#[A-Za-z0-9_.:-]+$/)
          }
          expect(attr.value.toLowerCase()).not.toContain('javascript:')
          expect(attr.value.toLowerCase()).not.toContain('vbscript:')
          expect(attr.value.toLowerCase()).not.toContain('data:')
        }
      }
      expect(svg!.querySelector('style')?.textContent || '').not.toContain('@import')
    })
  }
})
