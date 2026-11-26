# -*- coding: utf-8 -*-
"""
英文曲名直译 + 情绪标签引擎（离线词典规则版，无需联网/账号）
- translate_title(name): 英文文件名 → 中文直译（去作者/数字前缀，逐词词典翻译）
- detect_moods(name, dirpath): 依据「目录分类 + 标题关键词」打情绪标签
所有标签来自受控词表 CANON_MOODS，保证筛选口径一致。
"""
import re, os

# ---------- 受控情绪标签词表（筛选口径统一）----------
CANON_MOODS = [
    '温馨','治愈','欢快','愉悦','轻松','平静','舒缓','明亮','放松',
    '浪漫','柔情','深情','温暖','安定','希望','励志',
    '激昂','磅礴','史诗','力量','战斗','庄严','神圣',
    '紧张','悬疑','惊悚','恐怖','诡异','神秘','压迫',
    '压抑','深沉','忧郁','悲伤','哀伤','孤独','凄美',
    '空灵','梦幻','怀旧','复古','优雅','古典',
    '幽默','诙谐','童趣','俏皮',
    '动感','节奏','酷炫','律动','飞扬',
    '自然','开阔','辽阔','冥想',
]

# ---------- 目录分类 → 情绪标签（强信号，从具体到一般）----------
FOLDER_RULES = [
    ('磅礴激昂', ['激昂','磅礴','史诗','力量']),
    ('激昂',     ['激昂','力量']),
    ('简洁明快', ['明快','轻松','愉悦']),
    ('轻快欢悦', ['欢快','愉悦','轻松','明亮']),
    ('欢悦',     ['欢快','愉悦']),
    ('大气',     ['磅礴','深沉','庄严']),
    ('深沉',     ['深沉','压抑']),
    ('忧郁',     ['忧郁','悲伤']),
    ('摇滚',     ['动感','力量']),
    ('爵士',     ['优雅','放松','舒缓']),
    ('放克',     ['律动','酷炫','动感']),
    ('温和平静', ['平静','温馨','舒缓']),
    ('平静',     ['平静','舒缓']),
    ('柔情浪漫', ['浪漫','柔情','深情']),
    ('浪漫',     ['浪漫','柔情']),
    ('悲伤治愈', ['悲伤','治愈','哀伤']),
    ('治愈',     ['治愈','温暖']),
    ('儿童',     ['童趣','欢快','俏皮']),
    ('喜剧',     ['幽默','诙谐','俏皮']),
    ('恐怖',     ['恐怖','惊悚','压迫']),
    ('诡异',     ['诡异','神秘','悬疑']),
    ('悬疑',     ['悬疑','紧张']),
    ('游戏配乐', ['激昂','动感','战斗']),
    ('电子',     ['动感','节奏','酷炫']),
    ('冥想',     ['冥想','平静','放松']),
    ('双耳节拍', ['冥想','放松']),
    ('原声带',   ['史诗','电影感']),
    ('电影',     ['史诗','庄严','电影感']),
    ('古典',     ['古典','优雅']),
    ('舞蹈',     ['动感','律动','节奏']),
    ('流行',     ['欢快','动感']),
    ('假日',     ['欢快','温馨']),
    ('世界音乐', ['开阔','自然']),
    ('民族',     ['开阔','古典']),
    ('轻松聆听', ['轻松','舒缓']),
    (' Loop',    ['节奏','律动']),
    ('循环',     ['节奏','律动']),
]

# ---------- 标题关键词 → 情绪标签 ----------
WORD_MOODS = {
    # 浪漫/温情
    'love':['浪漫','深情'], 'lovers':['浪漫'], 'romantic':['浪漫','柔情'], 'romance':['浪漫'],
    'kiss':['浪漫','柔情'], 'heart':['深情','浪漫'], 'sweetheart':['浪漫'], 'beloved':['深情'],
    'tender':['柔情','温馨'], 'affection':['柔情'], 'intimate':['柔情'], 'valentine':['浪漫'],
    'wedding':['温馨','浪漫'], 'honeymoon':['浪漫'],
    # 欢快/愉悦
    'happy':['欢快','愉悦'], 'joy':['欢快','愉悦'], 'joyful':['欢快'], 'cheerful':['欢快','明亮'],
    'sunny':['明亮','愉悦'], 'sunshine':['明亮','欢快'], 'smile':['欢快','温馨'], 'laugh':['欢快'],
    'party':['欢快','动感'], 'celebration':['欢快','愉悦'], 'festive':['欢快'], 'dance':['动感','欢快'],
    'dancing':['动感','欢快'], 'fun':['欢快','俏皮'], 'playful':['俏皮','童趣'], 'bright':['明亮'],
    'upbeat':['欢快','动感'], 'lively':['欢快','动感'], 'merry':['欢快'],
    # 平静/治愈
    'calm':['平静','舒缓'], 'peace':['平静','安定'], 'peaceful':['平静','舒缓'], 'quiet':['平静'],
    'serene':['平静','空灵'], 'gentle':['舒缓','温馨'], 'soft':['舒缓','柔情'], 'mellow':['舒缓','放松'],
    'relax':['放松','舒缓'], 'relaxing':['放松','舒缓'], 'sleep':['平静','舒缓'], 'lullaby':['温馨','治愈'],
    'ambient':['空灵','舒缓'], 'still':['平静'], 'gentleness':['舒缓'], 'soothing':['治愈','舒缓'],
    'dream':['梦幻','空灵'], 'dreamy':['梦幻','空灵'], 'drift':['空灵','舒缓'], 'float':['空灵'],
    'zen':['冥想','平静'], 'meditation':['冥想','平静'], 'namaste':['冥想','平静'],
    # 悲伤/孤独
    'sad':['悲伤','忧郁'], 'sorrow':['悲伤','哀伤'], 'grief':['悲伤','哀伤'], 'mourn':['悲伤'],
    'cry':['悲伤','哀伤'], 'crying':['悲伤'], 'tears':['悲伤','凄美'], 'lonely':['孤独','悲伤'],
    'alone':['孤独'], 'solitude':['孤独','平静'], 'loss':['悲伤'], 'farewell':['悲伤','凄美'],
    'goodbye':['悲伤','怀旧'], 'miss':['悲伤','深情'], 'memory':['怀旧','深情'], 'memories':['怀旧'],
    'melancholy':['忧郁','悲伤'], 'blue':['忧郁'], 'depression':['压抑','忧郁'], 'despair':['压抑','悲伤'],
    'funeral':['悲伤','庄严'], 'death':['悲伤','压抑'], 'dying':['悲伤'], 'grave':['悲伤','压抑'],
    'broken':['悲伤','凄美'], 'pain':['悲伤','压抑'], 'empty':['孤独','空灵'],
    # 紧张/悬疑/惊悚
    'dark':['压抑','神秘'], 'darkness':['压抑','恐怖'], 'horror':['恐怖','惊悚'], 'scary':['惊悚','恐怖'],
    'creepy':['诡异','惊悚'], 'eerie':['诡异','神秘'], 'spooky':['诡异','惊悚'], 'haunted':['诡异','恐怖'],
    'ghost':['诡异','神秘'], 'nightmare':['惊悚','恐怖'], 'terror':['恐怖','惊悚'], 'fear':['惊悚','压迫'],
    'suspense':['悬疑','紧张'], 'suspenseful':['悬疑'], 'mystery':['神秘','悬疑'], 'mysterious':['神秘'],
    'tense':['紧张'], 'tension':['紧张','压迫'], 'urgent':['紧张'], 'chase':['紧张','动感'],
    'danger':['紧张','压迫'], 'thriller':['悬疑','紧张'], 'sinister':['诡异','压迫'],
    'drone':['压抑','空灵'], 'noise':['压迫','诡异'], 'distorted':['压迫','诡异'],
    # 激昂/史诗/战斗
    'epic':['史诗','磅礴'], 'hero':['激昂','励志'], 'heroic':['激昂','史诗'], 'victory':['激昂','欢快'],
    'triumph':['激昂','磅礴'], 'battle':['战斗','激昂'], 'war':['战斗','激昂'], 'fight':['战斗','激昂'],
    'power':['力量','激昂'], 'powerful':['力量','激昂'], 'strong':['力量'], 'brave':['励志','激昂'],
    'courage':['励志','激昂'], 'march':['激昂','庄严'], 'fanfare':['庄严','激昂'], 'trailer':['史诗','磅礴'],
    'cinematic':['史诗','电影感'], 'orchestral':['史诗','庄严'], 'symphony':['史诗','庄严'],
    'rise':['励志','希望'], 'rising':['激昂','希望'], 'awaken':['希望','激昂'], 'sky':['开阔','希望'],
    'freedom':['开阔','励志'], '胜利':['激昂','欢快'],
    # 温暖/希望
    'hope':['希望','温暖'], 'hopeful':['希望','明亮'], 'warm':['温暖','温馨'], 'warmth':['温暖'],
    'home':['温馨','安定'], 'family':['温馨'], 'childhood':['怀旧','温馨'], 'kid':['童趣'],
    'spring':['希望','明亮','自然'], 'dawn':['希望','明亮'], 'sunrise':['希望','明亮'],
    'rainbow':['希望','明亮'], 'angel':['神圣','空灵'], 'heaven':['神圣','空灵'],
    # 自然/开阔
    'nature':['自然','平静'], 'forest':['自然','平静'], 'ocean':['开阔','自然'], 'sea':['开阔'],
    'river':['自然','平静'], 'rain':['自然','平静'], 'snow':['平静','空灵'], 'wind':['自然','空灵'],
    'water':['自然','平静'], 'mountain':['开阔','自然'], 'sky':['开阔'], 'space':['空灵','神秘'],
    'cosmic':['空灵','神秘'], 'stars':['空灵','梦幻'], 'universe':['空灵','辽阔'],
    # 幽默/童趣
    'funny':['幽默','诙谐'], 'comedy':['幽默','诙谐'], 'silly':['俏皮','童趣'], 'joke':['幽默'],
    'clown':['幽默','童趣'], 'cartoon':['童趣','欢快'], 'circus':['童趣','欢快'], 'magic':['梦幻','童趣'],
    'whimsical':['梦幻','俏皮'], 'bounce':['俏皮','欢快'],
    # 风格/律动
    'jazz':['优雅','放松'], 'blues':['忧郁','深沉'], 'rock':['动感','力量'], 'funk':['律动','酷炫'],
    'groove':['律动','动感'], 'beat':['节奏','动感'], 'bass':['节奏','动感'], 'drum':['节奏','力量'],
    'techno':['酷炫','动感'], 'trance':['梦幻','动感'], 'electro':['酷炫','动感'], 'dubstep':['酷炫','压迫'],
    'hip':['动感','酷炫'], 'hop':['动感','酷炫'], 'house':['动感','律动'], 'disco':['酷炫','欢快'],
    'waltz':['优雅','怀旧'], 'ballad':['深情','舒缓'], 'piano':['舒缓','优雅'], 'acoustic':['自然','舒缓'],
    'classical':['古典','优雅'], 'string':['优雅','深沉'], 'orchestra':['史诗','庄严'],
    # 怀旧/复古
    'vintage':['怀旧','复古'], 'retro':['复古','怀旧'], 'old':['怀旧'], 'classic':['经典','怀旧'],
    'ancient':['古典','神秘'], 'medieval':['古典','神秘'], '800s':['怀旧'], '80s':['怀旧','复古'],
    '70s':['怀旧','复古'], '90s':['怀旧','复古'],
}

# ---------- 英文→中文 直译词典 ----------
EN_ZH = {
    # 冠词/介词/连词/代词
    'the':'', 'a':'', 'an':'', 'of':'之', 'in':'在', 'on':'上', 'at':'在', 'to':'致', 'for':'为',
    'with':'与', 'and':'与', 'or':'或', 'but':'但', 'from':'从', 'into':'入', 'through':'穿越',
    'you':'你', 'your':'你的', 'my':'我的', 'me':'我', 'we':'我们', 'our':'我们的', 'i':'我',
    'he':'他', 'she':'她', 'it':'它', 'they':'他们', 'this':'这', 'that':'那', 'these':'这些',
    'is':'是', 'are':'是', 'was':'曾是', 'were':'曾是', 'be':'是', 'been':'曾是', 'am':'是',
    'do':'做', 'does':'做', 'did':'做过', 'have':'有', 'has':'有', 'had':'曾有', 'will':'将',
    'not':'不', 'no':'无', 'yes':'是', 'all':'全部', 'one':'一', 'two':'二', 'three':'三', 'four':'四',
    'five':'五', 'six':'六', 'seven':'七', 'eight':'八', 'nine':'九', 'ten':'十', 'first':'第一',
    'second':'第二', 'last':'最后', 'next':'下一个', 'every':'每个', 'some':'一些', 'any':'任何',
    'more':'更多', 'less':'更少', 'very':'非常', 'so':'如此', 'too':'太', 'just':'只是',
    'up':'上', 'down':'下', 'out':'外', 'off':'关闭', 'over':'越过', 'under':'下', 'again':'再',
    'here':'这里', 'there':'那里', 'now':'现在', 'then':'那时', 'when':'何时', 'where':'何处',
    'why':'为何', 'how':'如何', 'what':'什么', 'who':'谁', 'which':'哪个', 'because':'因为',
    'if':'如果', 'can':'能', 'could':'可能', 'would':'将会', 'should':'应该', 'may':'也许', 'might':'或许',
    'new':'新', 'old':'旧', 'good':'好', 'bad':'坏', 'better':'更好', 'best':'最好', 'great':'伟大',
    'little':'小', 'small':'小', 'big':'大', 'large':'大', 'long':'长', 'short':'短', 'high':'高',
    'low':'低', 'far':'远', 'near':'近', 'right':'正确', 'left':'左', 'half':'半', 'full':'满',
    'empty':'空', 'open':'开', 'close':'关闭', 'black':'黑', 'white':'白', 'red':'红', 'blue':'蓝',
    'green':'绿', 'golden':'金色', 'gold':'金', 'silver':'银', 'gray':'灰', 'grey':'灰', 'dark':'黑暗',
    'light':'光', 'bright':'明亮', 'cold':'寒冷', 'cool':'酷', 'hot':'热', 'warm':'温暖', 'hot':'炎热',
    # 时间/自然
    'day':'日', 'night':'夜', 'morning':'清晨', 'evening':'黄昏', 'afternoon':'午后', 'midnight':'午夜',
    'time':'时间', 'hour':'小时', 'minute':'分钟', 'second':'秒', 'year':'年', 'month':'月', 'week':'周',
    'spring':'春', 'summer':'夏', 'autumn':'秋', 'fall':'秋', 'winter':'冬', 'season':'季节',
    'sun':'太阳', 'moon':'月亮', 'star':'星', 'stars':'繁星', 'sky':'天空', 'cloud':'云', 'rain':'雨',
    'snow':'雪', 'wind':'风', 'storm':'风暴', 'thunder':'雷', 'water':'水', 'ocean':'海洋', 'sea':'海',
    'river':'河流', 'lake':'湖', 'wave':'波浪', 'forest':'森林', 'tree':'树', 'flower':'花', 'grass':'草地',
    'mountain':'山', 'valley':'山谷', 'island':'岛屿', 'beach':'海滩', 'desert':'沙漠', 'earth':'大地',
    'world':'世界', 'space':'太空', 'universe':'宇宙', 'cosmic':'宇宙', 'nature':'自然', 'fire':'火',
    # 情感/抽象
    'love':'爱', 'lovers':'恋人', 'lover':'爱人', 'romance':'浪漫', 'romantic':'浪漫的', 'heart':'心',
    'soul':'灵魂', 'mind':'心灵', 'dream':'梦', 'dreams':'梦想', 'hope':'希望', 'hopeful':'充满希望',
    'fear':'恐惧', 'sad':'悲伤', 'sorrow':'悲伤', 'grief':'悲痛', 'tears':'泪水', 'cry':'哭泣',
    'joy':'喜悦', 'happy':'快乐', 'happiness':'幸福', 'smile':'微笑', 'lonely':'孤独', 'alone':'独自',
    'silence':'寂静', 'peace':'平静', 'calm':'宁静', 'quiet':'安静', 'memory':'回忆', 'memories':'回忆',
    'time':'时光', 'life':'生命', 'death':'死亡', 'death':'死亡', 'birth':'诞生', 'beginning':'开端',
    'end':'终结', 'eternity':'永恒', 'forever':'永远', 'destiny':'命运', 'fate':'命运', 'choice':'选择',
    'freedom':'自由', 'truth':'真理', 'beauty':'美丽', 'magic':'魔法', 'mystery':'神秘', 'secret':'秘密',
    'wonder':'奇迹', 'faith':'信念', 'courage':'勇气', 'brave':'勇敢', 'strength':'力量', 'power':'力量',
    'war':'战争', 'battle':'战斗', 'victory':'胜利', 'hero':'英雄', 'heroic':'英雄的', 'fight':'战斗',
    # 音乐/声音
    'music':'音乐', 'song':'歌', 'songs':'歌曲', 'sound':'声音', 'sounds':'声音', 'tone':'音调',
    'melody':'旋律', 'rhythm':'节奏', 'beat':'节拍', 'beats':'节拍', 'tempo':'速度', 'bpm':'每分钟节拍',
    'note':'音符', 'notes':'音符', 'chord':'和弦', 'harmony':'和声', 'noise':'噪音', 'silence':'静默',
    'piano':'钢琴', 'guitar':'吉他', 'violin':'小提琴', 'drum':'鼓', 'drums':'鼓', 'bass':'贝斯',
    'flute':'长笛', 'sax':'萨克斯', 'saxophone':'萨克斯', 'horn':'号角', 'harp':'竖琴', 'organ':'管风琴',
    'accordion':'手风琴', 'trumpet':'小号', 'cello':'大提琴', 'synth':'合成器', 'synthesizer':'合成器',
    'vocal':'人声', 'voice':'声音', 'choir':'合唱', 'chorus':'合唱', 'instrumental':'纯音乐',
    'theme':'主题', 'track':'曲目', 'mix':'混音', 'remix':'混音', 'version':'版本', 'edit':'剪辑',
    'intro':'前奏', 'outro':'尾声', 'sting':'短促音效', 'loop':'循环', 'sample':'采样', 'cover':'翻唱',
    'live':'现场', 'acoustic':'原声', 'instrumental':'器乐', 'background':'背景', 'bgm':'背景音乐',
    'soundtrack':'原声带', 'score':'配乐', 'ambient':'氛围', 'drone':'持续低鸣', 'foley':'拟音',
    # 风格/流派
    'rock':'摇滚', 'jazz':'爵士', 'blues':'蓝调', 'funk':'放克', 'pop':'流行', 'electronic':'电子',
    'electro':'电子', 'techno':' techno', 'trance':'迷幻舞曲', 'house':'浩室', 'disco':'迪斯科',
    'hip':'嘻哈', 'hop':'嘻哈', 'ragga':'雷鬼', 'reggae':'雷鬼', 'dub':'回响', 'metal':'金属',
    'classical':'古典', 'orchestral':'管弦', 'symphony':'交响', 'waltz':'华尔兹', 'ballad':'民谣',
    'folk':'民谣', 'country':'乡村', 'latin':'拉丁', 'tango':'探戈', 'salsa':'萨尔萨', 'riddim':'节奏',
    'dance':'舞曲', 'chill':'舒缓', 'chillout':'舒缓', 'ambient':'氛围', 'new':'新', 'age':'时代',
    'cinematic':'电影配乐', 'epic':'史诗', 'trailer':'预告片', 'action':'动作', 'adventure':'冒险',
    'comedy':'喜剧', 'horror':'恐怖', 'thriller':'惊悚', 'suspense':'悬念', 'drama':'剧情',
    'fantasy':'奇幻', 'sci':'科幻', 'fi':'科幻', 'space':'太空', 'game':'游戏', 'arcade':'街机',
    'cartoon':'卡通', 'children':'儿童', 'kids':'儿童', 'baby':'婴儿', 'toy':'玩具',
    'christmas':'圣诞', 'halloween':'万圣节', 'wedding':'婚礼', 'birthday':'生日', 'party':'派对',
    'holiday':'假日', 'festival':'节日', 'carnival':'嘉年华', 'circus':'马戏团',
    # 动作/状态词
    'walking':'行走', 'walk':'行走', 'running':'奔跑', 'run':'奔跑', 'dancing':'跳舞', 'dance':'跳舞',
    'flying':'飞翔', 'fly':'飞翔', 'falling':'坠落', 'fall':'坠落', 'rising':'上升', 'rise':'上升',
    'moving':'移动', 'motion':'运动', 'drive':'驾驶', 'driving':'驾驶', 'chase':'追逐', 'escape':'逃脱',
    'sleeping':'沉睡', 'sleep':'沉睡', 'awake':'清醒', 'wake':'醒来', 'breath':'呼吸', 'breathe':'呼吸',
    'waiting':'等待', 'wait':'等待', 'searching':'寻找', 'search':'寻找', 'finding':'发现', 'found':'发现',
    'lost':'迷失', 'lonely':'孤独', 'forgotten':'遗忘', 'remember':'记得', 'forget':'忘记',
    'melting':'融化', 'burning':'燃烧', 'burn':'燃烧', 'floating':'漂浮', 'floating':'漂浮',
    'twinkle':'闪烁', 'shining':'闪耀', 'shine':'闪耀', 'glowing':'发光', 'sparkle':'闪耀',
    'deep':'深邃', 'high':'高昂', 'low':'低沉', 'sweet':'甜美', 'bitter':'苦涩', 'sour':'酸',
    'soft':'柔和', 'hard':'强硬', 'smooth':'顺滑', 'rough':'粗粝', 'heavy':'沉重', 'light':'轻盈',
    'fast':'快速', 'slow':'缓慢', 'quick':'迅速', 'gentle':'轻柔', 'wild':'狂野', 'calm':'平静',
    'free':'自由', 'safe':'安全', 'home':'家', 'away':'远离', 'back':'归来', 'return':'回归',
    'again':'再次', 'forever':'永远', 'never':'永不', 'always':'总是', 'sometimes':'有时',
    # 常见专名/地名（保留可译部分）
    'london':'伦敦', 'paris':'巴黎', 'tokyo':'东京', 'new':'纽约' ,'york':'纽约', 'berlin':'柏林',
    'africa':'非洲', 'asia':'亚洲', 'europe':'欧洲', 'america':'美洲', 'india':'印度', 'china':'中国',
    'addis':'亚的斯', 'portland':'波特兰', 'california':'加州', 'hawaii':'夏威夷', 'mars':'火星',
    'angel':'天使', 'angels':'天使', 'devil':'恶魔', 'ghost':'幽灵', 'demon':'恶魔', 'god':'神',
    'castle':'城堡', 'temple':'寺庙', 'church':'教堂', 'palace':'宫殿', 'garden':'花园',
    'winter':'冬', 'summer':'夏', 'spring':'春', 'autumn':'秋',
    # 其它高频
    'story':'故事', 'tale':'传说', 'legend':'传奇', 'journey':'旅程', 'travel':'旅行', 'road':'路',
    'train':'火车', 'car':'汽车', 'bus':'巴士', 'plane':'飞机', 'ship':'船', 'boat':'小船',
    'city':'城市', 'town':'小镇', 'village':'村庄', 'street':'街道', 'room':'房间', 'house':'房子',
    'door':'门', 'window':'窗', 'clock':'时钟', 'time':'时间', 'fire':'火焰', 'ice':'冰',
    'glass':'玻璃', 'metal':'金属', 'wood':'木头', 'stone':'石头', 'paper':'纸', 'book':'书',
    'letter':'信', 'word':'文字', 'voice':'嗓音', 'name':'名字', 'number':'数字', 'zero':'零',
    'hundred':'百', 'thousand':'千', 'million':'百万', 'degrees':'度',
    # 补充：标题高频词（第二轮扩充）
    'away':'远离','hail':'致敬','queen':'女王','king':'国王','prince':'王子','princess':'公主',
    'hand':'手','trolley':'手推车','intermission':'幕间','brothers':'兄弟','brother':'兄弟',
    'carnival':'狂欢节','peril':'险境','invisible':'无形','pretty':'美丽','visible':'可见',
    'kona':'科纳','trio':'三重奏','duo':'二重奏','quartet':'四重奏','hail':'欢呼',
    'far':'远方','near':'附近','ahead':'前方','behind':'身后','beside':'身旁',
    'sting':'短音效','hype':'热烈','boost':'推进','drive':'驱动','pump':'泵动',
    'sax':'萨克斯','flute':'长笛','bell':'铃','bells':'钟声','whistle':'口哨',
    'croc':'鳄鱼','robot':'机器人','robotic':'机械','skater':'滑手','thought':'思绪',
    'bot':'机器人','pucker':'噘嘴','smells':'闻起来','grunge':'垃圾摇滚','italy':'意大利',
    'michigan':'密歇根','greens':'绿地','sand':'沙','castles':'城堡','castle':'城堡',
    'intractable':'棘手','selenium':'硒','phosphorus':'磷','moon':'月','magical':'神奇',
    'overture':'序曲','finale':'终曲','egmont':'埃格蒙特','parisian':'巴黎的',
    'lake':'湖','swan':'天鹅','dolphin':'海豚','eagle':'鹰','bird':'鸟','birds':'鸟儿',
    'butterfly':'蝴蝶','wolf':'狼','fox':'狐狸','cat':'猫','dog':'狗','horse':'马',
    'elephant':'大象','whale':'鲸鱼','insect':'昆虫','frog':'青蛙','snake':'蛇',
    'morning':'晨','noon':'正午','dusk':'暮','dawn':'黎明','midday':'正午',
    'frost':'霜','fog':'雾','mist':'薄雾','dew':'露','breeze':'微风','gale':'狂风',
    'thunderstorm':'雷暴','hurricane':'飓风','tornado':'龙卷风','volcano':'火山',
    'river':'河','stream':'溪流','brook':'小溪','pond':'池塘','waterfall':'瀑布',
    'meadow':'草地','field':'田野','hill':'山丘','cliff':'悬崖','cave':'洞穴',
    'desert':'沙漠','jungle':'丛林','swamp':'沼泽','prairie':'大草原',
    'ancient':'古老','future':'未来','future':'未来','modern':'现代','classic':'经典',
    'mystic':'神秘','mystical':'神秘','sacred':'神圣','holy':'神圣','divine':'神圣',
    'sorrow':'哀愁','melancholic':'忧郁','gloomy':'阴郁','dreary':'阴沉',
    'playful':'俏皮','witty':'机智','goofy':'滑稽','silly':'傻气',
    'triumphant':'胜利','glorious':'辉煌','majestic':'庄严','noble':'高贵',
    'tender':'温柔','passion':'激情','passionate':'热情','desire':'渴望',
    'longing':'思念','yearning':'渴望','regret':'遗憾','remorse':'悔恨',
    'joyful':'喜悦','bliss':'极乐','ecstasy':'狂喜','elation':'欢欣',
    'doom':'厄运','doomed':'注定灭亡','fatal':'致命','doom':'毁灭',
}

# 需要忽略的前缀：作者_-_ / freesound数字__用户__ / 纯编号
RE_ARTIST = re.compile(r'^[^_\-]{2,40}_-_', re.I)
RE_FS = re.compile(r'^\d{4,8}__[^_]+__', re.I)
RE_WORD = re.compile(r"[A-Za-z][A-Za-z']*")


def _title_part(name):
    base = os.path.splitext(name)[0]
    base = RE_FS.sub('', base)          # 去 freesound 数字前缀
    base = RE_ARTIST.sub('', base)      # 去 作者_-_
    base = base.replace('_', ' ').replace('-', ' ')
    base = re.sub(r'\([^)]*\)', ' ', base)  # 去括号补充说明
    return base.strip()


def translate_title(name):
    """英文文件名 → 中文直译。未知词保留英文，保证可回溯。"""
    base = _title_part(name)
    if not base:
        return ''
    # 若本身含中文，直接清理返回
    if re.search(r'[\u4e00-\u9fff]', base):
        return re.sub(r'\s+', ' ', base).strip()
    parts = []
    for tok in RE_WORD.findall(base):
        zh = EN_ZH.get(tok.lower())
        if zh == '':        # 冠词等虚词，省略
            continue
        if zh:
            parts.append(('cn', zh))
        else:
            parts.append(('en', tok))
    # 拼接：中文直连；英文之间空格；中英之间空格
    out = ''
    prev = None
    for kind, text in parts:
        if out and (prev == 'en' or kind == 'en'):
            out += ' '
        out += text
        prev = kind
    s = re.sub(r'\s+', ' ', out).strip()
    return s or base


def detect_moods(name, dirpath, max_tags=4):
    """依据目录分类 + 标题关键词，返回受控情绪标签列表。"""
    score = {}
    dlower = (dirpath or '').lower()
    # 1) 目录规则（强信号，权重高）
    for kw, moods in FOLDER_RULES:
        if kw.lower() in dlower:
            for m in moods:
                if m in CANON_MOODS:
                    score[m] = score.get(m, 0) + 3
    # 2) 标题关键词（去前缀后的标题部分）
    title = _title_part(name).lower()
    title_words = set(RE_WORD.findall(title))
    # 连同原始文件名再匹配一次（有些中文目录名带中文情绪词）
    raw = (name or '').lower()
    for w, moods in WORD_MOODS.items():
        hit = (w in title_words) or (len(w) > 3 and re.search(r'\b' + re.escape(w), title))
        if hit:
            for m in moods:
                if m in CANON_MOODS:
                    score[m] = score.get(m, 0) + 2
    # 3) 中文情绪词直接出现在文件名/目录
    for m in CANON_MOODS:
        if len(m) >= 2 and (m in raw or m in dlower):
            score[m] = score.get(m, 0) + 2
    if not score:
        # 兜底：按大类给一个中性标签
        if '配乐' in dlower or '音乐' in dlower:
            return ['舒缓']
        return []
    ranked = sorted(score.items(), key=lambda x: (-x[1], CANON_MOODS.index(x[0])))
    return [m for m, _ in ranked[:max_tags]]
