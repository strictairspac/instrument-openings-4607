PROFILE = {'title': '峰桥共测·粉末衍射机时索引',
 'direction': '连续更改单与空档分段',
 'summary': '大学公共实验室利用预约撤销和计划顺延释放短测机时。管理员将清洗与保养封口并入可检索的空档。',
 'object': '共享射线衍射仪的短测空档与故障撤回序列',
 'outcome': '可直接开展测量的起止时刻、预清洗分钟和发布来源序列',
 'workflow': ['汇入两台仪器的短测空档。', '核对样品台与培训版本。', '合并重叠保养区间。', '上线变更或故障撤回。', '实验员按测量时刻交样。']}

RECORDS = [{'id': 'XR-1',
  'instrument': 'Rig-A',
  'start': 100,
  'end': 250,
  'blocked': [[130, 165], [150, 170]],
  'team': 'public',
  'holders': ['powder'],
  'training': 'xrd-level-one',
  'released': True,
  'sequence': 2},
 {'id': 'XR-2',
  'instrument': 'Rig-B',
  'start': 185,
  'end': 290,
  'blocked': [],
  'team': 'public',
  'holders': ['powder'],
  'training': 'xrd-level-one',
  'released': True,
  'sequence': 1},
 {'id': 'XR-3',
  'instrument': 'Rig-C',
  'start': 185,
  'end': 290,
  'blocked': [],
  'team': 'alloy',
  'holders': ['thin-film'],
  'training': 'xrd-level-one',
  'released': True,
  'sequence': 1}]

POLICY = {'cleaning_minutes': {'powder': 10, 'thin-film': 20}, 'default_cleaning': 15, 'max_results': 8}

OTHER_POLICY = {'cleaning_minutes': {'powder': 10, 'thin-film': 20}, 'default_cleaning': 20, 'max_results': 8}

DEMOS = [({'start': 80, 'end': 300, 'holder': 'powder', 'training': ['xrd-level-one'], 'duration': 35},
  'XR-1'),
 ({'start': 190, 'end': 240, 'holder': 'powder', 'training': ['xrd-level-one'], 'duration': 35},
  'XR-1'),
 ({'start': 80, 'end': 300, 'holder': 'powder', 'training': [], 'duration': 35}, None)]

COMMANDS = {'revise_opening': '按连续序列发布完整空档。', 'withdraw_opening': '按故障单撤回空档，保持序列围栏。'}
