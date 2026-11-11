import { DOCUMENT_UPLOAD_ACCEPT } from '../../services/uploadFiles';
import { useEffect, useRef, useState } from "react";
import { Button } from "../../components/common/Button";
import { Icon } from "../../components/common/Icon";

export function DocumentUpload({
  uploading,
  onFilesSelected,
}: {
  uploading: boolean;
  onFilesSelected: (files: FileList | null) => void;
}) {
  const [dragging, setDragging] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const folderInput = useRef<HTMLInputElement>(null);
  useEffect(() => {
    folderInput.current?.setAttribute("webkitdirectory", "");
  }, []);
  return (
    <div
      className={"dropzone" + (dragging ? " dragging" : "")}
      onDragOver={(e) => {
        e.preventDefault();
        setDragging(true);
      }}
      onDragLeave={() => setDragging(false)}
      onDrop={(e) => {
        e.preventDefault();
        setDragging(false);
        if (!uploading) onFilesSelected(e.dataTransfer.files);
      }}
    >
      <span className="upload-symbol">
        <Icon name="upload" size={27} />
      </span>
      <h3>
        {uploading
          ? "파일을 저장하고 있어요…"
          : "파일을 여기에 끌어다 놓으세요"}
      </h3>
      <p>ZIP으로 한 번에, 또는 파일을 개별로 추가할 수 있어요.</p>
      <div className="upload-actions">
        <Button
          className="primary"
          disabled={uploading}
          onClick={() => input.current?.click()}
        >
          <Icon name="plus" size={17} />
          파일 선택
        </Button>
        <Button
          className="explorer-button"
          disabled={uploading}
          onClick={() => folderInput.current?.click()}
        >
          <Icon name="folder" size={17} />
          폴더 선택
        </Button>
      </div>
      <input
        ref={folderInput}
        disabled={uploading}
        type="file"
        multiple
        hidden
        aria-label="폴더 선택"
        onChange={(event) => {
          onFilesSelected(event.target.files);
          event.target.value = "";
        }}
      />
      <small>ZIP, PDF, 이미지, HWP·HWPX, Word, Excel, PowerPoint</small>
      <input
        ref={input}
        disabled={uploading}
        type="file"
        multiple
        accept={DOCUMENT_UPLOAD_ACCEPT}
        hidden
        onChange={(e) => {
          onFilesSelected(e.target.files);
          e.target.value = "";
        }}
      />
    </div>
  );
}
