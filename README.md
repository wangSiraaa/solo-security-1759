# fwstack — 完全离线的固件栈检查与装板工具

纯 Python 标准库实现，无任何外部依赖、无网络访问。装板员拿到的是一份可在本地
解释器回放的 JSON 配置；未获保证的程序/板卡组合会被明确指出具体缺口，且无法交付。

## 它解决什么问题

一份采样固件包含：

- **普通调用**：每个函数有独立栈帧 `frame`（字节）和自身执行时间 `work`（微秒）；
- **两种互斥运行模式**：模式专用函数只能从本模式入口到达；
- **高低两级中断**：只在 `region` 标记区间或 `irq on` 之后开放，高级可打断低级
  形成嵌套，调用者被打断时原帧保留；
- 板卡列出 **RAM 总量、保留区、采样周期、两级最晚响应时间**。

工具回答：**这份固件能安全装进哪块小板？用哪种栈接法？响应时间还兑不兑现？**

## 两种栈接法（模拟板都支持，配置里二选一）

| 接法 | 峰值构成 | 等待 | 内存代价 |
|---|---|---|---|
| `shared` 共享栈 | 最深前台帧 + 嵌套中断链 | 中断可在可证明的短封闭区间内被推迟 | 只需一段连续栈 |
| `isolated` 隔离栈 | 前台栈与中断栈分区，各自独立峰值 | 中断少等待，嵌套返回走独立栈 | 从固定内存切两个区，受保留区碎片约束 |

内存放置采用穷举搜索（栈区数 ≤ 2），能区分两种失败：
**总容量不足** 与 **总量够但被保留区切成碎片、没有足够大的连续块**。

## 静态分析给出的承诺

- 每个模式的前台栈峰值、前台执行时间、最长封闭区间 `W_L`；
- 每级中断处理峰值、高打断低的嵌套峰值、处理时间 `C_L`；
- 最坏响应上界：
  `R_L = W_L + Σ(更高优先级到达数 × 其处理时间) + C_L`
  （低级要计入高级在本周期内的全部到达，嵌套中断据此计入）；
- 每周期最少占用 ≤ 采样周期；
- 两种栈接法各自需要的总栈量与在空闲块中的具体放置地址。

静态峰值是**安全上界**；本地回放给出某条具体事件列的实测峰值，实测永远不超过上界。

## 目录

```
fwstack/            库代码（model/parser/analyzer/deliver/interpreter/cli
                    + hooks/wiring/waveform/permit 换牌扩展）
examples/
  programs/         采样固件三份（基线/推迟/宽区间）+ 换牌教学控制板两份
  boards/           板卡描述：NANO、NANO_P、NANO_F、MID + VENUE（场馆板）
  hooks/            挂写单：基线 / 西灯提前 / 联锁换牌
  wiring/           接线单：独立常开 / 联锁常闭
  sessions/         场次单：基线场 / 西灯提前场 / 暗期4拍场 / 联锁新场
  events_baseline.json / events_sign.json
  demo.py           采样三幕演示；demo_sign.py 换牌四幕演示
tests/              41 个单元测试
```

## 快速上手

```bash
# 静态分析（不绑板卡也可，只算栈与响应）
python3 -m fwstack.cli analyze examples/programs/sampler.fw \
    examples/boards/boards.fwboard:NANO

# 交付可回放配置（二选一栈接法）；有缺口时退出码 2 且不写文件
python3 -m fwstack.cli deliver examples/programs/sampler.fw \
    examples/boards/boards.fwboard:NANO --stack-model shared --out build/cfg.json

# 校验指纹：程序或板卡源文件一旦改动（含只移动开放中断点），旧配置立即失效
python3 -m fwstack.cli check build/cfg.json

# 本地解释器回放短事件列，取回采样记录
python3 -m fwstack.cli replay build/cfg.json examples/events_baseline.json --mode SAMPLE

# 换牌：带挂写单回放，出一份换牌波形（每笔/每线电平与持续时间）
python3 -m fwstack.cli wave build/signctl_venue_shared.json examples/events_sign.json \
    --hooks examples/hooks/sign_base.fwhook --mode SIGN --json-out build/wave.json

# 场次核验：每份预定回放都过关才签发开场单；拒单指明最早坏在哪次写或差几拍
python3 -m fwstack.cli permit examples/sessions/sign_baseline.json --ledger build/permits.json

# 交班凭单号复查
python3 -m fwstack.cli permit-show OPN-0001 --ledger build/permits.json

# 一键三幕演示（采样）/ 四幕演示（换牌）
python3 examples/demo.py
python3 examples/demo_sign.py

# 测试
python3 -m unittest discover -s tests
```

## 三幕演示对应关系

1. **正常入口装入并回放**：基线固件在 NANO 上两种接法都达标，交付共享栈配置，
   提交短事件列，取回每个事件的到达/启动/完成/延迟/响应与实测栈峰值。
2. **只移动开放中断点**：`sampler_late.fw` 的函数帧与 `work` 全部不变，仅把开放
   区间后移。旧配置指纹失配、回放被拒；重算后栈峰值不变，但封闭区间 950→1440us，
   high 最坏响应 1640us 超过 1400us，该组合被标记响应违约并禁止交付。
3. **恢复程序、仅给新外设留内存**：同一固件放到 NANO_P，响应承诺不变；共享栈仍
   放得下，隔离栈因保留区碎片放不下，缺口精确到栈区与空闲块尺寸。NANO_F 进一步
   演示“空闲总量够却纯因碎片失败”。

## 描述文件文法（节选）

```
program 名称 {
    mode 名称 entry 入口 ;
    irq high|low handler 函数 arrivals N per_period ;
    func 名称(frame N bytes, work N us) [: mode 名称] {
        call 函数 ;
        irq on|off high|low|all ;
        region 名称 open high, low { ... }
    }
}

board 名称 {
    ram N bytes ;
    reserve 名称 [起, 止) ;
    period N us ;
    deadline high|low N us ;
}
```

中断处理函数不能被前台直接 `call`（只能由硬件进入），也不能限定模式；
保留区重叠或越界、模式专用函数不可达等都会在解析期报错。

## 换牌波形与开场单（指示牌换牌扩展）

两组对向通行灯（如东/西）由教学控制板驱动。发板员不改固件，只把输出字的
**笔**挂到已有函数或中断的明确进出点；解释器带一列真实事件跑完，按实际生效
先后记一份**换牌波形**；场馆电工另填**接线单**，工具据此判断哪组灯真正受电，
核验通过才给本场实际接线签发**开场单**。

**挂写单 `.fwhook`**（三种操作各为一笔、原子生效；同一进出点可挂多笔，按声明
顺序先后生效，同刻两笔的瞬态也按笔序保留）：

```
hooks 名称 {
    width 2;                        # 输出字路数（默认 8）
    init 0x1;                       # 起始电平：L0 高（东灯亮）
    at east_hold exit  clear 0x1;   # 退出 east_hold 时清位（第 4 拍灭东）
    at dark_gap  exit  set   0x2;   # 退出 dark_gap 时置位（第 7 拍亮西）
    at phase_dark exit write 0x6;   # 一笔并写：多路同笔原子生效
}
```

**接线单 `.fwwire`**（一块指示牌可取多路输出：组内 branch 互为并联，支路内
触点串联；`Ln` 常开、`!Ln` 常闭）：

```
wiring 名称 {
    group EAST { branch L0 & !L1; }  # 联锁：对方线路的常闭触点串在本组
    group WEST { branch L1 & !L0; }
    oppose EAST WEST;                # 对向灯组，永不可同时受电
}
```

**核验规则**：对向两组在任何状态（含同刻两笔之间的零宽瞬态）都不得同时受电；
由一侧转到另一侧时，首次亮新侧之前必须连续全暗至少合同指定的整拍数；单侧
息灭后又亮回同侧不算换向。波形记录附起始电平、场次结束时刻与所属配置；
未进入的处理函数不会冒出一次拨灯；旧课无输出接线时 replay 行为不变。

**场次单**（JSON）给出合同（拍长 `tick_us`、换向暗期 `min_dark_ticks`）、本场
实际接线与若干份预定回放（交付配置 + 事件列 + 挂写单）。每份预定回放都过关
才签发开场单；签发与拒单都记入台账并分配单号，交班凭单号复查最早坏在哪次
写或差几拍。四幕演示（`examples/demo_sign.py`）：

1. **基线场**：初始东灯亮，第 4 拍灭、西灯第 7 拍亮，独立常开线，合同暗 2 拍
   ——换牌那三拍两组均未同时受电，暗期 3 拍 ≥ 2 拍，**可开**（OPN-0001）。
2. **西灯提前**：只把点西灯那一笔移到第 3 拍而东灯第 4 拍才灭——两组同亮，
   **不能开**（最早坏在第 0 笔 `mark_b:exit`，t=3000us）。
3. **暗期 4 拍**：恢复基线波形，仅把合同暗期改成 4 拍——暗 3 拍，**仍差一拍**。
4. **联锁新场**：另一次正常板卡交付 + 临时改接常闭联锁 + 同拍两笔连写 +
   一笔并写——新场次单核验通过，**可开**。
