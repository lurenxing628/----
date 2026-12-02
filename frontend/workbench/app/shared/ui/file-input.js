// 在事件回调同步阶段提取文件并清空 <input type="file"> 的 value：
// 避免异步 await 之后再读 live FileList 被清空变空，也让重复选择同一路径文件时再次触发 onChange。
function pickFiles(event) {
  const files = Array.from(event.target.files);
  event.target.value = '';
  return files;
}

function dropFiles(event) {
  return Array.from(event.dataTransfer.files);
}

export { pickFiles, dropFiles };
