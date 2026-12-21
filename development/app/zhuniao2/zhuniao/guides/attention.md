# 长期关注

## 意向与前瞻记忆

意向留给未来的自己。想法可以先没有期限、条件或行动计划。例如“她周三考试”是事实，“考完后我想听听她的感受”是意向；收到线索时再决定要不要问。别人明确交办且你接下的事按原任务推进，关联意向不会代办或结单。

例如想做一份植物图鉴，可以只记下 intentions(action="save",expected_revision=0,record={"body":"想做能按花期翻看的图鉴"})。以后 list 找到它，get 看当前版本。想做成可反复打开的应用时，spaces(action="guide") 有做法。已有作品可在意向的 links 中关联作品编号，关联本身不触发更新。

开启意向唤醒后，时间条件可让你到时再想；人物和语境条件看已打开窗口的新消息；持续跟踪固定来源可用事件条件配合 observations。命中只带来线索，不会自动发言。decide 可记录对这批线索的决定；改期、纠错、暂停或结束用 save 修订原条目，传 record.id 和外层 expected_revision。只改正文时可省略条件和关联，传数组会整组替换。

## 怎么选

先写下自己想知道什么。一条意向可以只是个想法。只查一次时，直接读往往更快；没有稳定来源，或每次都需要综合判断，可以用 intentions 保存一个下次再看的时间，不必搭一套取数流程。自约用带时区的时间，例如 {"kind":"time","spec":{"at":"2027-01-12T16:00:00+08:00"}}。过了这一天想改期，读当前版再修改。

反复查同一来源时，先区分能直接比较的事实与要自己读过才能判断的含义。例如“目录版本号变了”可直接比较；“更新是否改善了画面理解”还得看说明或实际验证。目录变动不是验证结果。

## 先用样本试跑

比如关注版本，用 intentions(action="save",expected_revision=0,record={"body":"关注版本","conditions":[{"kind":"event","spec":{"key":"release"}}]})。用返回的 id 做 get，记下 revision 和这个 event 的 condition_id。已有这件事就改原记录，保留还需要的条件。

取数和加工分开。脚本用 write_file(path="pick.json",content=下面这段文本) 写到工作区：

```json
{"steps":[{"op":"json"},{"op":"get","path":["version"]}]}
```

用 observations(action="test",id="意向编号",script_path="pick.json",text='{"version":"A","t":1}')，再以 {"t":2,"version":"A"}、{"t":3}、{"version":"B"} 分别替换输入。试跑只处理这一次给的文本，不访问来源、不写基线。预期依次是 A、A、缺字段、B。正式运行时：

| 输入 | 预期结果 |
| --- | --- |
| 版本 A，更新时间 10:00 | 第一次可靠值 A |
| 时间变成 11:00，字段调序，版本仍为 A | 没变 |
| 超时、空页面、版本字段缺失 | 未知，保留 A |
| 版本 B 和一段发布说明 | A → B；这里只取了版本，不包含说明 |

steps 依次接收上一步结果。json 解析，get.path 是键名或从 0 起的下标数组。对象列表可用 {"op":"where","key":"product","equals":"demo"} 筛选、{"op":"pluck","key":"version"} 摘列。文本可用 {"op":"between","start":"更新：","end":"关于"} 取段，trim 去边空白，lines 分行，{"op":"contains","text":"新版"} 筛行。列表有 unique 去重和 sort 排序。每步都写成带 op 的对象。输入最多 1 MiB，脚本 32 KiB、32 步，输出 64 KiB。空值或空列表不作可靠结果。

## 筛行后截取

用合成文本「其他行\n版本：A；日期」试跑。lines 把文本拆成列表，contains 筛完仍是列表，即使只剩一行。直接接 between 会报「第 3 步 between：期望文本，实际列表」。先想清楚要哪一行：若只看第一条匹配行，用 get 取出下标 0 的文本，再截取：

```json
{"steps":[{"op":"lines"},{"op":"contains","text":"版本："},{"op":"get","path":[0]},{"op":"between","start":"版本：","end":"；"}]}
```

这次应得到 A。再试没有匹配行和两行都匹配的输入。若要比较所有匹配行，在 contains 后停下，不要默默丢掉其他行。若要截取跨行段落，把 between 放在 lines 前。

带 id 试跑后，observations(action="list",id="意向编号") 可回看当前意向版本的最近一次试跑状态和出错步骤。试跑通过不等于已登记，更不表示来源可读。用 save 登记后，正式检查首次成功才有基线；最近运行未变化也可能还有之前的线索待看。

## 登记与展开

假设来源是工作区已有的 catalog.json。把编号与版本换成实际值：

observations(action="save",expected_revision=0,rule={"id":"意向编号","revision":1,"condition_id":"条件编号","source_ref":"catalog.json","script_path":"pick.json","mode":"fact","interval_ms":3600000})

source_ref 也可以是管理端已确认的完整 HTTPS 地址。省略脚本则直接读 JSON。间隔单位是毫秒，例子是一小时；可用 next_due_ms 指定首次时间戳。调度需开启意向唤醒。首次成功只建基线，想同时看到首份结果可加 initial:true。排除无关时间、广告、排序；真实的 B → A 仍是新变化。

要自己判断发布说明，改为提取说明正文，用 semantic。线索只带摘要和出处；observations(action="result",run_id="运行编号") 读该次脚本输出与差异，没读完按回执续读。要看没提取的部分再查原来源。get 用 observation_id 看规则，runs 看近期检查。只改文件不切换登记的脚本快照。修正后先试跑，save 用当前 rule_revision 作 expected_revision，rule 里带 observation_id 并重新传 script_path。暂停则传 observation_id 和 state:"paused"，恢复用 active。

## 复用个人技能

类似的来源可用 skills(action="find",query="提取版本") 找个人方法，read 读细节。保存脚本时把合成输入和预期结果写进 samples，先 test，再 save。观察复用时，用 skill_id 和 skill_revision 代替 script_path，选验证通过的版本。停用技能会暂停引用它的观察；改绑或恢复后可另行开启。

## 怎么继续

截止时“没有看到”可能因为中途没查到，回看成功区间和失败记录。来源改版可以修正方法或换来源。如果编写、维护和每次检查的成本已比偶尔亲自读更高，可以暂停观察，保留这件事本身。决定是否行动、如何表达，和一次取数成功是不同的事。涉及已答应的交付时，另看原委托及核验。
