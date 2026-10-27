import { Icon } from '../../components/common/Icon'

export function PreparationSteps() {
  return (
    <div className="steps">
      <span className="done">
        <b>1</b>공고 선택
        <Icon name="check" size={15} />
      </span>
      <i />
      <span className="current">
        <b>2</b>서류 업로드
      </span>
      <i />
      <span>
        <b>3</b>에이전트와 준비
      </span>
      <i />
      <span>
        <b>4</b>결과 다운로드
      </span>
    </div>
  )
}
