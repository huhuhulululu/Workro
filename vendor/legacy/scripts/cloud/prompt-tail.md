推送预检：开工第一步就对任务分支执行 git push --dry-run origin HEAD:<任务分支>。失败的话立即停下，回复「推送预检失败」并贴出原始错误，不要等做完才发现推不上去。
点名冒烟通过后推送任务分支，同一轮回修的全部改动合并成一次推送，不要攒到任务结束才推；推送一律写明目标分支：git push origin HEAD:refs/heads/<你的分支>，推送后贴 git ls-remote origin <你的分支>。推送失败按交回兜底，回复里直接贴出 git format-patch origin/<base>..HEAD --stdout 的完整内容及 sha256，超过 60000 字节按提交逐条分开贴。

通用要求：只改可写清单里的文件；不加任何任务书没要求的新功能、新子命令、新开关；事实与任务书不符时停下说明（写 `CLOUD_ASK.md`，其余能做的照做）。每项配「去掉修复就红」的负样本；既有用例保持通过，不得删改既有断言（确需修改的逐条说明）。测试不联网、不建真机、HOME 与状态目录与临时目录都指到测试自建的目录、不用 `nohup` 启动被测脚本、不靠 sleep 碰运气（用测试钩子控制时序）。提交信息用中文，不带任何署名行（提交后用 `git log -1 --format=%B` 自查，出现 `Co-authored-by` 就改掉再提交）。

验收在 macOS（自带 bash 3.2、BSD 工具、python 3.9）上运行，代码在 Linux 上也要能运行：宿主侧脚本不用 `stat -c` 单写（先 `-c` 再退 `-f`）、`readlink -f`、`date -d`、无后缀 `sed -i`、`grep -P`、`find -printf`、`flock`、`timeout`、`declare -A`、`${v,,}`、`mapfile`、`{var}>file`；`head -c 0` 在 BSD 上报错；命令替换里不放 heredoc，也不直接写 case 分支；变量后紧跟中文必须写 `${var}`；python 一律 python3 -I -B；按有无免密 sudo 分支的测试两条分支都要实跑。删除或销账类操作在结果不确定时保留记录、返回未确认；按唯一标识全字相等并核对归属来删除资源。