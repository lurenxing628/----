// 读取的到达时刻：成功读取信封离开传输出口（transport.js 的 answer，GET 与预检 POST 共用）时登记一次；命令回执不登记。
// 写入依据（shared/session/write-basis.js）据此判断一份读取是在某张票被明确判过期之前还是之后到达的，
// 所以拒绝与到达共用这一个只增不减的进程内逻辑时钟。到达时刻按读取对象记在 WeakMap 里，属于读取本身。
let clock = 0;
const arrivals = new WeakMap();

// 时钟走一格，返回新的时刻。
function tick() {
  return ++clock;
}

// 登记一份读取此刻到达，原样返回它。
function recordArrival(read) {
  arrivals.set(read, tick());
  return read;
}

// 这份读取是否在 moment 之后到达；没经过读取出口登记的对象没有到达时刻，一律不算。
function arrivedAfter(read, moment) {
  const arrival = arrivals.get(read);
  return arrival !== undefined && arrival > moment;
}

export { tick, recordArrival, arrivedAfter };
