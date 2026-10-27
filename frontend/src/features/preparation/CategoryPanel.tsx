import { useState } from 'react'
import type { Doc } from '../../types/workspace'
import { Button } from '../../components/common/Button'
import { Icon } from '../../components/common/Icon'
import { Panel } from '../../components/common/Panel'

type CategoryPanelProps = {
  categories: string[]
  documents: Doc[]
  onAdd: (category: string) => void
  onRemove: (category: string) => void
}

export function CategoryPanel({
  categories,
  documents: docs,
  onAdd,
  onRemove,
}: CategoryPanelProps) {
  const [editing, setEditing] = useState(false)
  const [newCategory, setNewCategory] = useState('')
  return (
    <Panel
      className="category-panel"
      title="분류 카테고리"
      action={
        <Button className="text-button" onClick={() => setEditing(!editing)}>
          <Icon name="settings" size={16} />
          {editing ? '완료' : '설정'}
        </Button>
      }
      description={
        <>
          이 기준으로 서류를 나눠 정리해요.
          <br />
          위에서부터 우선순위를 적용합니다.
        </>
      }
    >
      <div className="category-list">
        {categories.map((c, i) => (
          <div key={c}>
            <span className="category-number">
              {String(i + 1).padStart(2, '0')}
            </span>
            <Icon name="folder" size={17} />
            <strong>{c}</strong>
            {editing ? (
              <Button
                className="icon-button"
                aria-label={c + ' 카테고리 삭제'}
                onClick={() => onRemove(c)}
              >
                <Icon name="close" size={14} />
              </Button>
            ) : (
              <span className="category-count">
                {docs.filter((d) => d.category === c).length}
              </span>
            )}
          </div>
        ))}
      </div>
      {editing && (
        <form
          className="category-form"
          onSubmit={(e) => {
            e.preventDefault()
            const value = newCategory.trim()
            if (value && value !== '미분류' && !categories.includes(value)) {
              onAdd(value)
              setNewCategory('')
            }
          }}
        >
          <input
            aria-label="새 카테고리"
            placeholder="새 카테고리 이름"
            value={newCategory}
            onChange={(e) => setNewCategory(e.target.value)}
          />
          <Button
            type="submit"
            className="icon-button"
            aria-label="카테고리 추가"
          >
            <Icon name="plus" size={18} />
          </Button>
        </form>
      )}
    </Panel>
  )
}
